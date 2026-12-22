"""Transport and response handling for model completions."""

from collections.abc import Callable
from contextlib import aclosing, closing
from types import SimpleNamespace
from typing import TYPE_CHECKING
import asyncio
import math
import time

from ._lazy import lazy_names

if TYPE_CHECKING:
    import httpx
    import openai
    import requests

__getattr__ = _lazy = lazy_names(globals(), {"httpx": "httpx", "openai": "openai", "requests": "requests"})


class IncompleteCompletionError(RuntimeError):
    """The provider stopped before returning a complete response."""

    def __init__(self, *args, response=None, code="incomplete_reply"):
        super().__init__(*args)
        self.code = code
        # Save only the numeric usage on failures. A truncated reply may
        # contain sensitive code, even when no patch can be recovered.
        usage = field(response, "usage")
        self.token_usage = token_counts(usage, pricing=field(response, "x_nanogpt_pricing"))
        self.prompt_cache = prompt_cache_counts(usage, self.token_usage[0])


def field(obj, name, default=None):
    """Read a field from an SDK object or a JSON-style completion."""
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def token_counts(usage, *, pricing=None) -> tuple[int, int, int]:
    """Normalize optional provider metadata without putting raw data into reports."""
    def count(value):
        if type(value) is int:
            return max(value, 0)
        if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 20:
            return int(value)
        return 0

    if not usage and pricing:
        prompt = count(field(pricing, "inputTokens") or field(pricing, "cacheCreationInputTokens"))
        completion = count(field(pricing, "outputTokens"))
    else:
        prompt = count(field(usage, "prompt_tokens") or field(usage, "input_tokens"))
        completion = count(field(usage, "completion_tokens") or field(usage, "output_tokens"))
    return prompt, completion, count(field(usage, "total_tokens")) or (prompt + completion)


def prompt_cache_counts(usage, prompt):
    """Read optional, disjoint subsets of input tokens from Responses or Chat."""
    details = field(usage, "input_tokens_details")
    if details is None:
        details = field(usage, "prompt_tokens_details")
    result = {}
    for key in ("cached_tokens", "cache_write_tokens"):
        n = field(details, key)
        if n is None:
            continue
        if type(n) is not int or n < 0:
            return {}
        result[key] = n
    return result if sum(result.values()) <= prompt else {}


def check_finish_reason(reason, part=None, *, response=None):
    if field(part, "tool_calls") or field(part, "function_call") or field(part, "refusal"):
        raise IncompleteCompletionError(
            "The model returned a tool call or refusal instead of a complete text response.", response=response
        )
    if reason in ("length", "max_tokens"):
        raise IncompleteCompletionError(
            f"The reply hit the output limit ({reason}). Try a smaller edit or increase the token limit.",
            response=response, code="truncated_reply",
        )
    if reason in ("content_filter", "refusal", "error", "cancelled", "canceled", "tool_calls", "function_call"):
        raise IncompleteCompletionError(f"LLM completion was incomplete (finish_reason: {reason}).", response=response)


def assistant_text(response):
    """Read a completed text choice from either the SDK or an injected client."""
    choices = field(response, "choices")
    choice = choices[0] if isinstance(choices, (list, tuple)) and choices else None
    message = field(choice, "message")
    check_finish_reason(field(choice, "finish_reason"), message, response=response)
    text = field(message, "content")
    if not isinstance(text, str):
        raise ValueError("The model returned no assistant text. Check the model and chat endpoint.")
    return text


def completion(content, usage, finish_reason):
    message = SimpleNamespace(content=content)
    choice = SimpleNamespace(message=message, finish_reason=finish_reason)
    return SimpleNamespace(choices=[choice], usage=usage)


class _StreamCompletion:
    def __init__(self):
        self.parts = []
        self.finish_reason = None
        self.usage = None

    def consume(self, chunk, on_token):
        if getattr(chunk, "usage", None) is not None:
            self.usage = chunk.usage
        if not chunk.choices:
            return
        choice = chunk.choices[0]
        check_finish_reason(choice.finish_reason, choice.delta, response=self)
        text = getattr(choice.delta, "content", None)
        if text is not None and not isinstance(text, str):
            raise IncompleteCompletionError("Invalid text in LLM stream.", response=self)
        if self.finish_reason is not None and text:
            raise IncompleteCompletionError("Received content after the final choice.", response=self)
        if choice.finish_reason is not None:
            self.finish_reason = choice.finish_reason
        if text is not None:
            self.parts.append(text)
        if text:
            on_token(text)

    def result(self):
        if self.finish_reason is None:
            raise IncompleteCompletionError("LLM stream ended before a terminal completion event.", response=self)
        if not self.parts:
            raise IncompleteCompletionError("The model stream returned no assistant text.", response=self)
        return completion("".join(self.parts), self.usage, self.finish_reason)


def consume_stream(stream, on_token: Callable[[str], None]):
    result = _StreamCompletion()
    # Original SDK 1.x streams expose the response, but no context manager.
    with closing(stream.response):
        for chunk in stream:
            result.consume(chunk, on_token)
    return result.result()


async def aconsume_stream(stream, on_token: Callable[[str], None]):
    result = _StreamCompletion()
    async with aclosing(stream.response):
        async for chunk in stream:
            result.consume(chunk, on_token)
    return result.result()


def _retry_delay(exc, attempt, max_retries):
    status = exc.response.status_code
    if attempt >= max_retries or not (status == 429 or 500 <= status < 600):
        return None
    delay = 1.5 * 2 ** attempt
    try:
        retry_after = float(exc.response.headers.get("retry-after", ""))
    except ValueError:
        pass
    else:
        if math.isfinite(retry_after) and retry_after >= 0:
            delay = retry_after
    return min(delay, 30)


def request_with_backoff(send, max_retries):
    """Only retry initial HTTP requests. Never replay streamed tokens."""
    attempt = 0
    while True:
        try:
            return send()
        except (_lazy("openai").APIStatusError, _lazy("requests").HTTPError) as exc:
            delay = _retry_delay(exc, attempt, max_retries)
            if delay is None:
                raise
            time.sleep(delay)
            attempt += 1


async def arequest_with_backoff(send, max_retries):
    attempt = 0
    while True:
        try:
            return await send()
        except (_lazy("openai").APIStatusError, _lazy("httpx").HTTPStatusError) as exc:
            delay = _retry_delay(exc, attempt, max_retries)
            if delay is None:
                raise
            await asyncio.sleep(delay)
            attempt += 1


async def run_concurrently(items, work, limit):
    """Await bounded workers and drain them before their shared client closes."""
    pending = iter(items)

    async def worker():
        for item in pending:
            await work(item)

    tasks = [asyncio.create_task(worker()) for _ in range(min(len(items), limit))]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
