"""Direct Claude Messages requests for the CLI's --anthropic flag."""

import logging
import os
import re
import time
from importlib.util import find_spec
from types import SimpleNamespace
from typing import TYPE_CHECKING

from ._completion import IncompleteCompletionError, check_finish_reason, completion
from ._diagnostics import diagnostic_logger
from ._lazy import lazy_names

if TYPE_CHECKING:
    import anthropic

logger = logging.getLogger(__name__)
__getattr__ = _lazy = lazy_names(globals(), {"anthropic": "anthropic"})

URL = "https://api.anthropic.com"
MODEL = "claude-sonnet-5-6"
KEYS = ("CLAUDE_API_KEY", "ANTHROPIC_API_KEY")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
# Thinking counts toward max_tokens, even though its text is not returned.
GENERATION_TOKENS = 64000
REPAIR_THINKING_TOKENS = 16000
# The SDK only repeats a request that failed before its reply started.
MAX_RETRIES = 5
# Streams carry keepalives, so a longer silence means the connection is gone.
SILENCE_SECONDS = 600
MISSING_KEY = "Set CLAUDE_API_KEY or ANTHROPIC_API_KEY for --anthropic."
MISSING_SDK = "Install the Claude client for --anthropic: pip install 'patchling[anthropic]'"


class RequestError(RuntimeError):
    """A failed request, described without quoting the provider's message."""

    def __init__(self, message, *, kind, status=None):
        super().__init__(message)
        self.kind = kind
        self.status_code = status


class DeadlineError(TimeoutError):
    """The reply outlasted --generation-timeout."""


def api_key():
    return next((key for name in KEYS if (key := os.environ.get(name, "").strip())), "")


def installed():
    return find_spec("anthropic") is not None


def _request_error(exc):
    if not isinstance(exc, _lazy("anthropic").APIStatusError):
        return RequestError("The connection to Claude failed. Provider usage is unknown.", kind="connection_error")
    kind = exc.error_code or exc.type
    if not isinstance(kind, str) or not re.fullmatch(r"[a-z_]{1,64}", kind):
        kind = "api_error"
    message = f"Claude returned HTTP {exc.status_code} ({kind})."
    # An empty balance has no code of its own. Without this hint it looks like a bad request.
    if "credit balance is too low" in str(exc.api_message).lower():
        kind, message = "credit_balance", "The Claude API credit balance is too low."
    return RequestError(message, kind=kind, status=exc.status_code)


def _usage(raw):
    """Count cached input too. Claude reports it outside input_tokens."""
    def count(name):
        value = getattr(raw, name, None)
        return value if type(value) is int and value > 0 else 0

    read, write = count("cache_read_input_tokens"), count("cache_creation_input_tokens")
    prompt, output = count("input_tokens") + read + write, count("output_tokens")
    return SimpleNamespace(prompt_tokens=prompt, completion_tokens=output, total_tokens=prompt + output,
                           prompt_tokens_details={"cached_tokens": read, "cache_write_tokens": write})


def _completed(message):
    result = SimpleNamespace(usage=_usage(message.usage))
    reason = message.stop_reason
    details = getattr(message.usage, "output_tokens_details", None)
    if details is not None:
        # Explains a reply that ran out of room before its patch.
        diagnostic_logger(logger).info("Claude used %s of %s output tokens for thinking.",
                                       details.thinking_tokens, result.usage.completion_tokens)
    check_finish_reason({"tool_use": "tool_calls"}.get(reason, reason), response=result)
    if reason not in ("end_turn", "stop_sequence"):
        raise IncompleteCompletionError(f"Claude stopped before completing the reply ({reason}).", response=result)
    text = "".join(block.text for block in message.content if block.type == "text")
    if not text.strip():
        raise IncompleteCompletionError("Claude returned no text.", response=result)
    return completion(text, result.usage, "stop")


def generate(*, api_key, model, messages, max_tokens=None, reasoning_effort=None, timeout=None, on_token=None,
             base_url=URL, temperature=None, budget_tokens=None):
    """Stream one reply. Current models reject temperature and thinking budgets, so neither is sent."""
    from .core import _convert_openai_message_to_anthropic

    if base_url != URL or not api_key:
        raise ValueError("Claude requests need a direct Claude API key.")
    sdk = _lazy("anthropic")
    request = dict(model=model, max_tokens=max_tokens or GENERATION_TOKENS,
                   system="\n".join(m["content"] for m in messages if m["role"] == "system"),
                   messages=[_convert_openai_message_to_anthropic(m) for m in messages if m["role"] != "system"])
    if reasoning_effort:
        request["output_config"] = {"effort": reasoning_effort}
    request["timeout"] = min(timeout or SILENCE_SECONDS, SILENCE_SECONDS)
    deadline = None if timeout is None else time.monotonic() + timeout
    try:
        with sdk.Anthropic(api_key=api_key, base_url=URL, max_retries=MAX_RETRIES) as client:
            with client.messages.stream(**request) as stream:
                # Keepalives reset the read timeout but are not events here.
                # Check the deadline whenever thinking or text does arrive.
                for event in stream:
                    if deadline is not None and time.monotonic() > deadline:
                        raise DeadlineError("Claude did not finish before the generation timeout.")
                    if on_token is not None and event.type == "text":
                        on_token(event.text)
                return _completed(stream.get_final_message())
    except sdk.APITimeoutError:
        raise DeadlineError("The Claude request timed out.") from None
    except sdk.APIError as exc:
        raise _request_error(exc) from None
