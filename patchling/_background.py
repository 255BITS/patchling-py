"""One direct OpenAI Responses request for a long-running diff. Reading a saved one only sends GET requests."""

import inspect
import math
import re
import threading
import time
from collections.abc import Mapping
from functools import partial
from typing import TYPE_CHECKING

from ._completion import IncompleteCompletionError, completion, field, prompt_cache_counts, token_counts
from ._lazy import lazy_names

if TYPE_CHECKING:
    import httpx

__getattr__ = _lazy = lazy_names(globals(), {"httpx": "httpx"})

# Seconds to allow for the provider's target, in addition to the ordinary
# client timeout. An explicit --generation-timeout always replaces the total.
WINDOW_SECONDS = {"soonest": 0, "2h": 7200, "8h": 28800}
_URL = "https://api.openai.com/v1"


class BackgroundError(RuntimeError):
    """An OpenAI background proposal was not submitted or could not be read.

    `code` is stable. The message can change. It never contains the response ID.
    """

    def __init__(self, message, code):
        super().__init__(message)
        self.code = code


class PendingResponseError(BackgroundError):
    """The provider accepted a job but we could not obtain its result."""

    def __init__(self):
        super().__init__("Timed out waiting for OpenAI. A paid proposal may still be running.", "background_pending")


class SubmissionUncertainError(BackgroundError):
    """The POST may have started a paid job, but no reply with its ID arrived."""

    def __init__(self):
        super().__init__("Could not confirm submission to OpenAI Responses. A paid proposal may still be running.",
                         "submission_uncertain")


class SubmissionTimeoutError(SubmissionUncertainError):
    """The POST got no reply in time."""


class UnreadableReplyError(BackgroundError):
    """The reply does not say how the job ended, so a later read can still succeed. Keep the ID."""

    def __init__(self, response=None):
        usage = field(response, "usage")
        self.token_usage = token_counts(usage)
        self.prompt_cache = prompt_cache_counts(usage, self.token_usage[0])
        super().__init__("Could not read the reply from OpenAI Responses. The proposal may still be available.",
                         "retrieval_failed")


class SubmissionServerError(BackgroundError):
    """The initial POST returned a server error without a response resource."""

    def __init__(self, reply):
        self.status = reply.status_code
        delay = reply.headers.get("retry-after", "0").strip()
        self.retry_after = int(delay) if delay.isascii() and delay.isdigit() and len(delay) <= 6 else None
        super().__init__(f"OpenAI Responses submission returned HTTP {self.status}.", "background_submission")


def _submitted(reply):
    # A failed POST can still have cost money. Keep failures that carry a
    # response ID or usage out of the no-result category. Never post twice.
    if 500 <= reply.status_code < 600:
        try:
            data = reply.json()
        except ValueError:
            data = {}
        fields = {"id", "response_id", "response", "usage", "output", "status"}
        if isinstance(data, dict) and not any(isinstance(obj, dict) and fields.intersection(obj)
                                              for obj in (data, data.get("error"))):
            raise SubmissionServerError(reply)
    # A timeout or a redirect can come from a proxy that already passed the request on.
    rejected = 400 <= reply.status_code < 500 and reply.status_code != 408
    return _decode(reply, "submission_rejected" if rejected else "submission_uncertain")


def _input(content):
    if isinstance(content, str):
        return content
    parts = []
    for part in content:
        if part["type"] == "text":
            parts.append({"type": "input_text", "text": part["text"]})
        elif part["type"] == "image_url":
            parts.append({"type": "input_image", "image_url": part["image_url"]["url"]})
        else:
            raise ValueError("Unsupported diff input for the Responses API.")
    return parts


def _completed(data):
    """Return the final text. Only an answer that OpenAI clearly gave may end the job."""
    def reject(reason):
        raise IncompleteCompletionError(reason, response=data)

    def expect(readable):
        if not readable:
            raise UnreadableReplyError(data)

    ended = data.get("status") in ("failed", "cancelled", "incomplete")
    expect(ended or data.get("status") == "completed")
    for name in ("error", "incomplete_details"):
        if not ended and data.get(name):
            expect(isinstance(data[name], dict))
            ended = True
    if ended:
        reject("OpenAI did not complete the proposal. Check the generation limit and provider status.")
    output = data.get("output")
    expect(isinstance(output, list) and output)
    parts = []
    for item in output:
        expect(isinstance(item, dict) and isinstance(item.get("type"), str))
        if item["type"] == "reasoning":
            continue
        if item["type"] != "message" or item.get("status") == "incomplete":
            reject("Expected completed assistant text in the background response.")
        expect(item.get("status") == "completed" and item.get("role") == "assistant"
               and item.get("phase") in (None, "final_answer", "commentary")
               and isinstance(item.get("content"), list))
        for block in item["content"]:
            expect(isinstance(block, dict) and isinstance(block.get("type"), str))
            if block["type"] != "output_text":
                reject("The background response included a refusal or non-text content.")
            expect(isinstance(block.get("text"), str))
            if item.get("phase") != "commentary":
                parts.append(block["text"])
    text = "".join(parts)
    if not text.strip():
        reject("The background response had no final assistant text.")
    return completion(text, data.get("usage"), "stop")


def _decode(reply, code):
    if not reply.is_success:
        warning = " A paid proposal may still be running." if code == "submission_uncertain" else ""
        raise BackgroundError(f"OpenAI Responses returned HTTP {reply.status_code}.{warning}", code)
    try:
        data = reply.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise BackgroundError("Invalid response from OpenAI Responses.", code)
    return data


def _response_id(value, code):
    """Check an ID before it can enter a request URL."""
    if not isinstance(value, str) or not re.fullmatch(r"resp_[a-zA-Z0-9_-]{1,240}", value):
        raise BackgroundError("Missing or invalid OpenAI response ID.", code)
    return value


def _send(client, method, path, seconds, **body):
    """Send one request and stop waiting for it after `seconds`.

    The timeouts of httpx restart with every byte that arrives, so a slow reply
    could hold up the caller for any time. The thread closes its own client.
    """
    result = []

    def work():
        try:
            with client:
                result.append((client.request(method, path, timeout=min(60, seconds), **body), None))
        except BaseException as exc:
            result.append((None, exc))

    worker = threading.Thread(target=work, name="patchling-openai", daemon=True)
    worker.start()
    worker.join(min(seconds, threading.TIMEOUT_MAX))
    if not result:
        raise _lazy("httpx").ReadTimeout("The reply took too long.")
    reply, error = result[0]
    if error is not None:
        raise error
    return reply


def _wait(api_key, key, deadline, *, window, data=None):
    """Poll one response. Without `data` from its submission, the first read happens at once."""
    # A GET can safely be retried on a dropped connection. Never resubmit
    # the original POST, even if the final result becomes unavailable.
    queue_interval = 60.0 if window != "soonest" else 10.0
    immediate = data is None
    data = data or {"status": "queued"}
    delay = 2.0
    while data.get("status") in ("queued", "in_progress"):
        if not immediate:
            time.sleep(min(delay, max(0, deadline - time.monotonic())))
        immediate = False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise PendingResponseError()
        delay = min(queue_interval if data["status"] == "queued" else 10.0, delay * 1.5)
        try:
            reply = _send(_client(api_key), "GET", "responses/" + key, remaining)
        except _lazy("httpx").RequestError:
            continue
        if reply.status_code in (408, 429) or 500 <= reply.status_code < 600:
            retry = reply.headers.get("retry-after", "")
            if retry.isascii() and retry.isdigit() and len(retry) <= 6:
                delay = max(delay, int(retry))
            continue
        if reply.status_code == 404:
            raise BackgroundError("OpenAI Responses returned HTTP 404. Use the key of the account that submitted the "
                                  "proposal. OpenAI keeps a response only for a limited time.",
                                  "background_unavailable")
        data = _decode(reply, "background_expired" if reply.status_code == 410 else "retrieval_failed")
        if data.get("id") != key:
            raise BackgroundError("OpenAI returned a different response ID.", "retrieval_failed")
        if data.get("status") == "in_progress":
            delay = min(delay, 10.0)
    return _completed(data)


def _check_provider(api_key, base_url):
    if base_url != _URL:
        raise BackgroundError("Background proposals work only with OpenAI itself. Use openai_options().",
                              "unsupported_provider")
    if not isinstance(api_key, str) or not api_key.strip():
        raise BackgroundError("Background proposals need a direct OpenAI key. Use openai_options().",
                              "missing_provider_key")


def _seconds(timeout, window):
    """Check the window and the total wait in seconds, and fill in the default."""
    if not isinstance(window, str) or window not in WINDOW_SECONDS:
        raise ValueError("Expected completion_window to be soonest, 2h or 8h.")
    if timeout is None:
        return 1800 + WINDOW_SECONDS[window]
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout < math.inf:
        raise ValueError("timeout must be a finite positive number of seconds.")
    return timeout


def _client(api_key):
    return _lazy("httpx").Client(base_url=_URL + "/", headers={"Authorization": "Bearer " + api_key.strip()},
                                 follow_redirects=False)


def generate(*, api_key, base_url, model, messages, max_tokens=None, reasoning_effort=None, timeout=None,
             temperature=None, budget_tokens=None, completion_window="soonest", before_submit=None,
             on_accepted=None):
    """Submit one proposal, pass its private ID to `on_accepted`, then poll for the usual completion."""
    _check_provider(api_key, base_url)
    seconds = _seconds(timeout, completion_window)
    body = dict(model=model, background=True, store=False, instructions=messages[0]["content"],
                input=[{"role": "user", "content": _input(messages[1]["content"])}])
    if max_tokens is not None:
        body["max_output_tokens"] = max_tokens
    if reasoning_effort:
        body["reasoning"] = {"effort": reasoning_effort}
    if temperature is not None and temperature != 1.0 and not re.match(r"^gpt-6(?:[.-]|$)", model):
        body["temperature"] = temperature
    if completion_window != "soonest":
        body["background_options"] = {"completion_window": completion_window}
        body["service_tier"] = "default"
    client = _client(api_key)  # A wrong network setting fails here, before the submission is recorded.
    if before_submit is not None:
        before_submit(body, completion_window)
    deadline = time.monotonic() + seconds
    try:
        data = _submitted(_send(client, "POST", "responses", seconds, json=body))
    except _lazy("httpx").TimeoutException:
        raise SubmissionTimeoutError() from None
    except _lazy("httpx").RequestError:
        raise SubmissionUncertainError() from None
    key = _response_id(data.get("id"), "submission_uncertain")
    if on_accepted is not None:
        # An error here stops the wait. The accepted job is never submitted again.
        result = on_accepted(key)
        if inspect.isawaitable(result):
            getattr(result, "close", lambda: None)()
            raise BackgroundError("on_accepted returned an awaitable, so the response ID was not saved. "
                                  "Pass a regular function.", "id_not_saved")
    return _wait(api_key, key, deadline, window=completion_window, data=data)


def retrieve(response_id, *, api_key, base_url=_URL, timeout=None, completion_window="soonest"):
    """Read a proposal that was accepted earlier. There is nothing here to submit."""
    _response_id(response_id, "invalid_response_id")
    _check_provider(api_key, base_url)
    seconds = _seconds(timeout, completion_window)
    return _wait(api_key, response_id, time.monotonic() + seconds, window=completion_window)


def transport(options, *, api_key, base_url, model, timeout, call_llm, on_token):
    """Check the `openai_background` option of `generate_diff` and return its client.

    Other functions never see this client, so a shared set of options cannot
    turn a relevance check or a repair into a delayed job.
    """
    _check_provider(api_key, base_url)
    if not isinstance(model, str) or not model.strip():
        raise BackgroundError("Background proposals need an explicit model. Use openai_options().", "missing_model")
    if call_llm is not None or on_token is not None:
        raise TypeError("openai_background cannot be combined with call_llm or on_token.")
    if not isinstance(options, Mapping):
        raise TypeError("Expected openai_background to be a dictionary of options.")
    # A misspelled on_accepted would lose the ID of a paid job.
    if unknown := set(options) - {"completion_window", "on_accepted"}:
        raise TypeError(f"Unknown openai_background options: {', '.join(sorted(map(str, unknown)))}. "
                        "Expected completion_window or on_accepted.")
    on_accepted = options.get("on_accepted")
    if on_accepted is not None and (not callable(on_accepted) or any(
            map(inspect.iscoroutinefunction, (on_accepted, getattr(on_accepted, "__call__", None))))):
        raise TypeError("Expected on_accepted to be a regular function that takes the response ID.")
    window = options.get("completion_window", "soonest")
    _seconds(timeout, window)
    return partial(generate, completion_window=window, on_accepted=on_accepted)


def reconnect_openai_diff(
    response_id: str,
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    completion_window: str = "soonest",
    timeout: float | None = None,
    model: str | None = None,
    reasoning_effort: str | None = None,
) -> dict[str, str | int]:
    """Read an accepted background proposal again with GET requests only.

    Pass the ID from `on_accepted` and `**openai_options()`. `timeout` limits
    the whole wait in seconds. `model` and `reasoning_effort` are accepted
    because `openai_options` returns them. They are not sent. The result
    holds `diff`, `prompt_tokens`, `completion_tokens` and `total_tokens`.
    """
    from .core import _parse_diff_response

    start = time.monotonic()
    response = retrieve(response_id, api_key=api_key, base_url=base_url, timeout=timeout,
                        completion_window=completion_window)
    _, diff, prompt, completion_tokens, total = _parse_diff_response(response, start, None)
    return dict(diff=diff, prompt_tokens=prompt, completion_tokens=completion_tokens, total_tokens=total)
