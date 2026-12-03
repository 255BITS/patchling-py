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


def check_finish_reason(reason):
    if reason in ("length", "content_filter"):
        raise IncompleteCompletionError(f"LLM completion was incomplete (finish_reason: {reason}).")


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
        text = getattr(choice.delta, "content", None)
        if self.finish_reason is not None and text:
            raise IncompleteCompletionError("Received content after the final choice.")
        if choice.finish_reason is not None:
            check_finish_reason(choice.finish_reason)
            self.finish_reason = choice.finish_reason
        if text:
            self.parts.append(text)
            on_token(text)

    def result(self):
        if self.finish_reason is None:
            raise IncompleteCompletionError("LLM stream ended before a terminal completion event.")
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
