"""Save the ID of a background proposal and read it again from Python. Mirrors test/background.test.js."""

import json
import logging
import threading
import time
from functools import partial
from types import SimpleNamespace

import httpx
import pytest

import patchling
from patchling import BackgroundError, _background, generate_diff, openai_options, reconnect_openai_diff

URL = "https://api.openai.com/v1/responses"
ID = "resp_abc-123"
CLIENT = httpx.Client
PATCH = "--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-old\n+new\n"
ACCEPTED = {"id": ID, "status": "queued"}
MESSAGE = {"type": "message", "role": "assistant", "status": "completed", "phase": "final_answer",
           "content": [{"type": "output_text", "text": "```diff\n" + PATCH + "```"}]}
FINAL = {**ACCEPTED, "status": "completed", "output": [{"type": "reasoning"}, MESSAGE],
         "usage": {"input_tokens": 125, "output_tokens": 50, "total_tokens": 175}}
RESULT = {"diff": PATCH, "prompt_tokens": 125, "completion_tokens": 50, "total_tokens": 175}


@pytest.fixture
def wire(monkeypatch):
    """Answer every request from `replies`. Nothing here can open a connection."""
    wire = SimpleNamespace(now=0, requests=[], replies=[], times=[], sleeps=[])

    def sleep(seconds):
        wire.sleeps.append(seconds)
        wire.now += seconds

    def handle(request):
        wire.requests.append(request)
        wire.times.append(wire.now)
        reply = wire.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, httpx.Response) else httpx.Response(200, json=reply)

    client = httpx.Client
    monkeypatch.setattr(_background, "time", SimpleNamespace(monotonic=lambda: wire.now, sleep=sleep))
    monkeypatch.setattr(_background.httpx, "Client",
                        lambda **options: client(transport=httpx.MockTransport(handle), **options))
    monkeypatch.setenv("OPENAI_API_KEY", "ambient-openai")
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "other-secret")
    monkeypatch.setenv("PATCHLING_LLM_BASE_URL", "https://elsewhere.invalid/v1")
    return wire


def direct(**options):
    return {**openai_options(api_key="direct-test", model="gpt-6.3-astra", reasoning_effort="xhigh"), **options}


def generate(background, **options):
    return generate_diff("File: a.txt\nContent:\nold", "edit", openai_background=background, **direct(**options))


def methods(wire):
    return [request.method for request in wire.requests]


def test_save_the_id_before_polling_and_reconnect_without_a_second_submission(wire):
    wire.replies.extend([ACCEPTED, httpx.ReadTimeout("lost read"), {**ACCEPTED, "status": "in_progress"}, FINAL, FINAL])
    saved = []

    def save(response_id):
        assert methods(wire) == ["POST"] and not wire.sleeps
        saved.append(response_id)
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        generate({"on_accepted": save})
    assert saved == [ID]
    assert reconnect_openai_diff(saved[0], **direct()) == RESULT
    assert reconnect_openai_diff(saved[0], **direct()) == RESULT
    assert methods(wire) == ["POST", "GET", "GET", "GET", "GET"]
    assert wire.times[1] == 0  # The first read of a saved ID does not wait.
    for request in wire.requests[1:]:
        assert str(request.url) == f"{URL}/{ID}" and not request.content
        assert request.headers["authorization"] == "Bearer direct-test"


def test_a_failing_callback_stops_after_one_post_and_a_lost_post_has_no_callback(wire):
    wire.replies.extend([ACCEPTED, httpx.ConnectError("sensitive"), httpx.ReadTimeout("sensitive"), FINAL])
    saved = []

    def full_disk(response_id):
        saved.append(response_id)
        raise OSError("disk full")

    with pytest.raises(OSError, match="disk full"):
        generate({"on_accepted": full_disk})
    for _ in range(2):
        with pytest.raises(BackgroundError, match="may still be running") as lost:
            generate({"on_accepted": saved.append})
        assert lost.value.code == "submission_uncertain" and "sensitive" not in str(lost.value)
    # An immediately completed job is saved too.
    assert generate({"on_accepted": saved.append}) == PATCH
    assert saved == [ID, ID]
    assert methods(wire) == ["POST"] * 4


def test_a_callback_keeps_its_own_network_error(wire):
    wire.replies.append(ACCEPTED)

    def save(_):
        raise httpx.ReadTimeout("private store")

    with pytest.raises(httpx.ReadTimeout, match="private store"):
        generate({"on_accepted": save})
    assert methods(wire) == ["POST"]


def test_request_matches_the_other_packages(wire):
    wire.replies.extend([ACCEPTED, FINAL])
    usage = []
    assert generate({}, on_usage=usage.append, temperature=0.5) == PATCH
    assert usage == [{key: RESULT[key] for key in ("prompt_tokens", "completion_tokens", "total_tokens")}]
    body = json.loads(wire.requests[0].content)
    assert set(body) == {"model", "background", "store", "instructions", "input", "reasoning"}
    assert body["background"] is True and body["store"] is False and body["reasoning"] == {"effort": "xhigh"}
    assert body["model"] == "gpt-6.3-astra" and "File: a.txt" in body["input"][0]["content"]
    wire.replies.append(FINAL)
    generate({"completion_window": "2h"}, max_tokens=5000)
    body = json.loads(wire.requests[-1].content)
    assert body["background_options"] == {"completion_window": "2h"} and body["service_tier"] == "default"
    assert body["max_output_tokens"] == 5000


@pytest.mark.parametrize("window, timeout, deadline", [
    ("soonest", None, 1800), ("2h", None, 9000), ("8h", None, 30600), ("8h", 30, 30),
])
def test_waiting_ends_without_giving_up_the_job(wire, window, timeout, deadline):
    wire.replies.extend([ACCEPTED] * 1200)
    for start in (lambda: generate({"completion_window": window}, timeout=timeout),
                  lambda: reconnect_openai_diff(ID, **direct(), completion_window=window, timeout=timeout)):
        wire.now = 0
        wire.requests.clear()
        wire.sleeps.clear()
        with pytest.raises(BackgroundError) as pending:
            start()
        assert pending.value.code == "background_pending" and ID not in str(pending.value)
        assert wire.now == deadline and methods(wire).count("POST") <= 1
        assert max(wire.sleeps) <= (60 if window != "soonest" else 10)


@pytest.mark.parametrize("change, error, code", [
    (dict(base_url="https://elsewhere.invalid"), BackgroundError, "unsupported_provider"),
    (dict(base_url=None), BackgroundError, "unsupported_provider"),
    (dict(api_key=None), BackgroundError, "missing_provider_key"),
    (dict(api_key="  "), BackgroundError, "missing_provider_key"),
    (dict(model=None), BackgroundError, "missing_model"),
    (dict(call_llm=lambda **_: None), TypeError, None),
    (dict(on_token=print), TypeError, None),
    *((dict(timeout=seconds), ValueError, None) for seconds in (0, -1, float("nan"), float("inf"), True, "4")),
])
def test_wrong_settings_stop_before_any_request(wire, change, error, code):
    with pytest.raises(error) as refused:
        generate({}, **change)
    assert getattr(refused.value, "code", None) == code
    assert not wire.requests


async def asynchronous(_):
    raise AssertionError


class AsynchronousObject:
    async def __call__(self, _):
        raise AssertionError


@pytest.mark.parametrize("background, error", [
    ("2h", TypeError), ({"on_accepted": True}, TypeError), ({"on_accepted": asynchronous}, TypeError),
    ({"on_accepted": AsynchronousObject()}, TypeError), ({"onAccepted": print}, TypeError), ({"timeout": 3}, TypeError),
    *(({"completion_window": window}, ValueError) for window in ("3h", "", None, 2, ["2h"])),
])
def test_wrong_background_options_stop_before_any_request(wire, background, error):
    with pytest.raises(error):
        generate(background)
    assert not wire.requests


def test_a_callback_that_was_never_awaited_is_an_error(wire):
    wire.replies.append(ACCEPTED)
    with pytest.raises(BackgroundError) as lost:
        generate({"on_accepted": lambda response_id: asynchronous(response_id)})
    assert lost.value.code == "id_not_saved" and methods(wire) == ["POST"]


def test_no_ambient_key_or_endpoint_reaches_a_background_request(wire):
    with pytest.raises(BackgroundError):
        generate_diff("file", "edit", openai_background={})
    with pytest.raises(BackgroundError):
        reconnect_openai_diff(ID)
    assert not wire.requests


@pytest.mark.parametrize("response_id", [
    "", None, False, "../test", "resp_", "resp_private?query", "resp_a\n", "resp_" + "a" * 241, "resp_é",
])
def test_reconnect_checks_the_id_before_any_request(wire, response_id):
    with pytest.raises(BackgroundError) as refused:
        reconnect_openai_diff(response_id, **direct())
    assert refused.value.code == "invalid_response_id" and not wire.requests


def test_reconnect_checks_its_settings_before_any_request(wire):
    with pytest.raises(BackgroundError) as refused:
        reconnect_openai_diff(ID, **direct(base_url="https://elsewhere.example/"))
    assert refused.value.code == "unsupported_provider"
    for options in ({"completion_window": "3h"}, {"timeout": 0}):
        with pytest.raises(ValueError):
            reconnect_openai_diff(ID, **direct(), **options)
    assert not wire.requests


@pytest.mark.parametrize("reply, code", [
    (httpx.Response(307, headers={"Location": "https://elsewhere.invalid"}), "retrieval_failed"),
    (httpx.Response(401, text="sensitive"), "retrieval_failed"),
    (httpx.Response(200, text="sensitive"), "retrieval_failed"),
    ({**FINAL, "id": "resp_other"}, "retrieval_failed"),
    (httpx.Response(404, text="sensitive"), "background_unavailable"),
    (httpx.Response(410, text="sensitive"), "background_expired"),
    ({"id": ID}, "retrieval_failed"),
    ({**FINAL, "status": "cancelling"}, "retrieval_failed"),
    ({**FINAL, "status": ["queued"]}, "retrieval_failed"),
    ({**FINAL, "output": []}, "retrieval_failed"),
    ({**FINAL, "status": "cancelled"}, "incomplete_reply"),
    ({**FINAL, "output": [MESSAGE, {"type": "function_call"}]}, "incomplete_reply"),
])
def test_reconnect_reads_once_and_names_the_failure(wire, reply, code):
    wire.replies.append(reply)
    with pytest.raises((BackgroundError, patchling.IncompleteCompletionError)) as failure:
        reconnect_openai_diff(ID, **direct())
    assert failure.value.code == code
    assert not any(text in str(failure.value) for text in (ID, "resp_other", "sensitive", "direct-test"))
    assert methods(wire) == ["GET"]


@pytest.mark.parametrize("reply, code", [
    (httpx.Response(400, text="sensitive"), "submission_rejected"),
    (httpx.Response(307, headers={"Location": "https://elsewhere.invalid"}), "submission_uncertain"),
    (httpx.Response(408, text="sensitive"), "submission_uncertain"),
    (httpx.Response(409, text="sensitive"), "submission_rejected"),
    (httpx.Response(429, text="sensitive"), "submission_rejected"),
    (httpx.Response(500, text="sensitive"), "background_submission"),
    (httpx.Response(500, json=ACCEPTED), "submission_uncertain"),
    (httpx.Response(200, text="sensitive"), "submission_uncertain"),
    ({**ACCEPTED, "id": "../tasks"}, "submission_uncertain"),
])
def test_a_refused_submission_is_never_repeated(wire, reply, code):
    wire.replies.append(reply)
    with pytest.raises(BackgroundError) as failure:
        generate({"completion_window": "2h"})
    assert failure.value.code == code and "sensitive" not in str(failure.value)
    assert methods(wire) == ["POST"]


def test_patchling_does_not_log_the_id(wire, caplog):
    caplog.set_level(logging.DEBUG, logger="patchling")
    wire.replies.extend([ACCEPTED, httpx.Response(503), FINAL, FINAL])
    generate({"on_accepted": lambda _: None})
    reconnect_openai_diff(ID, **direct())
    assert not [record for record in caplog.records
                if record.name.startswith("patchling") and ID in record.getMessage()]


@pytest.mark.parametrize("replies, code", [([], "submission_uncertain"), ([ACCEPTED], "background_pending")])
def test_the_wait_ends_on_time_when_a_reply_never_does(wire, monkeypatch, replies, code):
    """The timeouts of httpx restart with every byte, so they cannot end this wait."""
    release = threading.Event()

    def handle(request):
        if replies:
            return httpx.Response(200, json=replies.pop())
        release.wait(20)
        return httpx.Response(200, json=FINAL)

    client = partial(CLIENT, transport=httpx.MockTransport(handle))
    monkeypatch.setattr(_background.httpx, "Client", client)
    monkeypatch.setattr(_background, "time", SimpleNamespace(monotonic=time.monotonic, sleep=lambda _: None))
    start = time.monotonic()
    try:
        with pytest.raises(BackgroundError) as late:
            generate({}, timeout=0.5)
        assert late.value.code == code and 0.4 < time.monotonic() - start < 10
    finally:
        release.set()
