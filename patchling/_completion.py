"""Transport and response handling for synchronous model completions."""

from collections.abc import Callable
from contextlib import closing
from types import SimpleNamespace
import math
import time

import openai
import requests


class IncompleteCompletionError(RuntimeError):
    """The provider stopped before returning a complete response."""


def field(obj, name, default=None):
    """Read a field from an SDK object or a JSON-style completion."""
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def check_finish_reason(reason):
    if reason in ("length", "content_filter"):
        raise IncompleteCompletionError(f"LLM completion was incomplete (finish_reason: {reason}).")


def completion(content, usage, finish_reason):
    message = SimpleNamespace(content=content)
    choice = SimpleNamespace(message=message, finish_reason=finish_reason)
    return SimpleNamespace(choices=[choice], usage=usage)


def consume_stream(stream, on_token: Callable[[str], None]):
    parts = []
    finish_reason = usage = None
    # The original 1.x Stream exposes its response but has no context manager.
    with closing(stream.response):
        for chunk in stream:
            if getattr(chunk, "usage", None) is not None:
                usage = chunk.usage
            if not chunk.choices:  # Final usage-only chunk
                continue
            choice = chunk.choices[0]
            if choice.finish_reason is not None:
                check_finish_reason(choice.finish_reason)
                finish_reason = choice.finish_reason
            text = getattr(choice.delta, "content", None)
            if text:
                parts.append(text)
                on_token(text)
    # The SDK consumes the SSE sentinel. A terminal choice distinguishes a
    # complete answer from a connection closed after a usable diff prefix.
    if finish_reason is None:
        raise IncompleteCompletionError("LLM stream ended before a terminal completion event.")
    return completion("".join(parts), usage, finish_reason)


def request_with_backoff(send, max_retries):
    """Only retry initial HTTP requests. Never replay streamed tokens."""
    attempt = 0
    while True:
        try:
            return send()
        except (openai.APIStatusError, requests.HTTPError) as exc:
            status = exc.response.status_code
            if attempt >= max_retries or not (status == 429 or 500 <= status < 600):
                raise
            delay = 1.5 * 2 ** attempt
            try:
                retry_after = float(exc.response.headers.get("retry-after", ""))
            except ValueError:
                pass
            else:
                if math.isfinite(retry_after) and retry_after >= 0:
                    delay = retry_after
            time.sleep(min(delay, 30))
            attempt += 1
