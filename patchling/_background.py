"""One direct OpenAI Responses request for a long-running CLI diff."""

import re
import time

import httpx

from ._completion import IncompleteCompletionError, completion

# Seconds to allow for the provider's target, in addition to the ordinary
# client timeout. An explicit --generation-timeout always replaces the total.
WINDOW_SECONDS = {"soonest": 0, "2h": 7200, "8h": 28800}


class PendingResponseError(RuntimeError):
    """The provider accepted a job but we could not obtain its result."""


class UnavailableResponseError(ValueError):
    """No background result is available under this response ID."""

    def __init__(self, status):
        self.reason = "expired" if status == 410 else "unavailable"
        super().__init__(f"OpenAI Responses returned HTTP {status}.")


class SubmissionServerError(RuntimeError):
    """The initial POST returned a server error without a response resource."""

    def __init__(self, reply):
        self.status = reply.status_code
        delay = reply.headers.get("retry-after", "0").strip()
        self.retry_after = int(delay) if delay.isascii() and delay.isdigit() and len(delay) <= 6 else None
        super().__init__(f"OpenAI Responses submission returned HTTP {self.status}.")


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
    return _decode(reply)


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
    def reject(reason):
        raise IncompleteCompletionError(reason, response=data)

    if data.get("status") != "completed" or data.get("error") or data.get("incomplete_details"):
        reject("OpenAI did not complete the proposal. Check the generation limit and provider status.")
    output = data.get("output")
    if not isinstance(output, list):
        reject("Missing assistant output in the background response.")
    parts = []
    for item in output:
        if not isinstance(item, dict):
            reject("Invalid item in the background response.")
        if item.get("type") == "reasoning":
            continue
        if (item.get("type") != "message" or item.get("role") != "assistant"
                or item.get("phase") not in (None, "final_answer", "commentary")
                or not isinstance(item.get("content"), list)
                or item.get("status") != "completed"):
            reject("Expected completed assistant text in the background response.")
        for block in item["content"]:
            if (not isinstance(block, dict) or block.get("type") != "output_text"
                    or not isinstance(block.get("text"), str)):
                reject("The background response included a refusal or non-text content.")
            if item.get("phase") != "commentary":
                parts.append(block["text"])
    text = "".join(parts)
    if not text.strip():
        reject("The background response had no final assistant text.")
    return completion(text, data.get("usage"), "stop")


def _decode(reply):
    if not reply.is_success:
        raise ValueError(f"OpenAI Responses returned HTTP {reply.status_code}.")
    try:
        data = reply.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise ValueError("Invalid response from OpenAI Responses.")
    return data


def _response_id(data):
    key = data.get("id")
    if not isinstance(key, str) or not re.fullmatch(r"resp_[a-zA-Z0-9_-]{1,240}", key):
        raise ValueError("Missing or invalid OpenAI response ID.")
    return key


def _wait(client, data, deadline, *, queue_interval=10.0, immediate=False):
    # A GET can safely be retried on a dropped connection. Never resubmit
    # the original POST, even if the final result becomes unavailable.
    key = _response_id(data)
    delay = 2.0
    while data.get("status") in ("queued", "in_progress"):
        if not immediate:
            time.sleep(min(delay, max(0, deadline - time.monotonic())))
        immediate = False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise PendingResponseError("Timed out waiting for the accepted OpenAI response.")
        delay = min(queue_interval if data["status"] == "queued" else 10.0, delay * 1.5)
        try:
            reply = client.get("responses/" + key, timeout=min(60, remaining))
        except httpx.TransportError:
            continue
        if reply.status_code in (408, 429) or 500 <= reply.status_code < 600:
            retry = reply.headers.get("retry-after", "")
            if retry.isascii() and retry.isdigit() and len(retry) <= 6:
                delay = max(delay, int(retry))
            continue
        if reply.status_code in (404, 410):
            raise UnavailableResponseError(reply.status_code)
        data = _decode(reply)
        if data.get("id") != key:
            raise ValueError("OpenAI returned a different response ID.")
        if data.get("status") == "in_progress":
            delay = min(delay, 10.0)
    return _completed(data)


def retrieve(*, api_key, response_id, timeout, completion_window):
    """Read a previously accepted response. No submission or provider fallback."""
    if not api_key:
        raise ValueError("Direct OpenAI credentials are required.")
    data = {"id": response_id, "status": "queued"}
    _response_id(data)
    seconds = timeout or 1800 + WINDOW_SECONDS[completion_window]
    with httpx.Client(base_url="https://api.openai.com/v1/", headers={"Authorization": "Bearer " + api_key},
                      follow_redirects=False) as client:
        return _wait(client, data, time.monotonic() + seconds, immediate=True,
                     queue_interval=60.0 if completion_window != "soonest" else 10.0)


def generate(*, api_key, base_url, model, messages, max_tokens, reasoning_effort=None, timeout=None,
             temperature=None, budget_tokens=None, completion_window="soonest", checkpoint=None):
    """Adapt the CLI's generation inputs and return the usual completion."""
    if base_url != "https://api.openai.com/v1" or not api_key:
        raise ValueError("Background generation requires direct OpenAI credentials.")
    body = dict(model=model, background=True, store=False, max_output_tokens=max_tokens,
                instructions=messages[0]["content"],
                input=[{"role": "user", "content": _input(messages[1]["content"])}])
    if reasoning_effort:
        body["reasoning"] = {"effort": reasoning_effort}
    if temperature is not None and temperature != 1.0 and not re.match(r"^gpt-6(?:[.-]|$)", model):
        body["temperature"] = temperature
    if completion_window not in WINDOW_SECONDS:
        raise ValueError("Invalid OpenAI background completion window.")
    if completion_window != "soonest":
        body["background_options"] = {"completion_window": completion_window}
        body["service_tier"] = "default"
    seconds = timeout if timeout is not None else 1800 + WINDOW_SECONDS[completion_window]
    with httpx.Client(base_url=base_url + "/", headers={"Authorization": "Bearer " + api_key},
                      follow_redirects=False) as client:
        if checkpoint is not None:
            checkpoint.dispatch(body, completion_window)
        deadline = time.monotonic() + seconds
        try:
            data = _submitted(client.post("responses", json=body, timeout=min(60, seconds)))
        except httpx.TimeoutException:
            raise
        except httpx.RequestError:
            raise ValueError("Could not confirm submission to OpenAI Responses.") from None
        if checkpoint is not None:
            checkpoint.accept(_response_id(data))
        return _wait(client, data, deadline, queue_interval=60.0 if completion_window != "soonest" else 10.0)
