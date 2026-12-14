"""Transport and response handling for model completions."""

from collections.abc import Callable
from contextlib import aclosing, closing
from types import SimpleNamespace
import asyncio
import httpx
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


def check_finish_reason(reason, part=None):
    if field(part, "tool_calls") or field(part, "function_call") or field(part, "refusal"):
        raise IncompleteCompletionError("The model returned a tool call or refusal instead of a complete text response.")
    if reason in ("length", "max_tokens"):
        raise IncompleteCompletionError(
            f"The reply hit the output limit ({reason}). Try a smaller edit or increase the token limit."
        )
    if reason in ("content_filter", "refusal", "error", "cancelled", "canceled", "tool_calls", "function_call"):
        raise IncompleteCompletionError(f"LLM completion was incomplete (finish_reason: {reason}).")


def assistant_text(response):
    """Read a completed text choice from either the SDK or an injected client."""
    choices = field(response, "choices")
    choice = choices[0] if isinstance(choices, (list, tuple)) and choices else None
    message = field(choice, "message")
    check_finish_reason(field(choice, "finish_reason"), message)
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
        check_finish_reason(choice.finish_reason, choice.delta)
        text = getattr(choice.delta, "content", None)
        if text is not None and not isinstance(text, str):
            raise IncompleteCompletionError("Invalid text in LLM stream.")
        if self.finish_reason is not None and text:
            raise IncompleteCompletionError("Received content after the final choice.")
        if choice.finish_reason is not None:
            self.finish_reason = choice.finish_reason
        if text is not None:
            self.parts.append(text)
        if text:
            on_token(text)

    def result(self):
        if self.finish_reason is None:
            raise IncompleteCompletionError("LLM stream ended before a terminal completion event.")
        if not self.parts:
            raise IncompleteCompletionError("The model stream returned no assistant text.")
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
        except (openai.APIStatusError, requests.HTTPError) as exc:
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
        except (openai.APIStatusError, httpx.HTTPStatusError) as exc:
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
