"""Exercise the CLI generation transport with one POST and retriable reads."""

import json
from types import SimpleNamespace
import sys

import httpx
import pytest

from patchling import _background, core

PATCH = "--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-old\n+new\n"
BASE = "https://api.openai.com/v1/responses"
KEY = "resp_1-def"
ACCEPTED = {"id": KEY, "status": "queued"}
POLLING = {**ACCEPTED, "status": "in_progress"}
TEXT = {"type": "output_text", "text": "```diff\n" + PATCH + "```"}
MESSAGE = {"type": "message", "role": "assistant", "status": "completed", "content": [TEXT]}
FINAL = {
    "id": KEY,
    "status": "completed",
    "output": [{"type": "reasoning"}, MESSAGE],
    "usage": {"input_tokens": 600, "output_tokens": 80, "total_tokens": 680},
}


@pytest.fixture
def job(tmp_path, monkeypatch, fake_tiktoken):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", "openai-test-key")
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "unrelated-secret")
    monkeypatch.setenv("PATCHLING_LLM_BASE_URL", "https://elsewhere.example/v1")
    (tmp_path / "a.txt").write_text("old\n")
    job = SimpleNamespace(now=0, requests=[], replies=[], times=[])
    clock = SimpleNamespace(monotonic=lambda: job.now, sleep=lambda t: setattr(job, "now", job.now + t))
    monkeypatch.setattr(_background, "time", clock)
    original = httpx.Client

    def handle(request):
        assert request.headers["authorization"] == "Bearer openai-test-key"
        assert b"unrelated-secret" not in request.content
        job.requests.append(request)
        job.times.append(job.now)
        out = job.replies.pop(0)
        if isinstance(out, Exception):
            raise out
        if isinstance(out, httpx.Response):
            return out
        return httpx.Response(200, json=out)

    def client(**options):
        return original(transport=httpx.MockTransport(handle), **options)

    monkeypatch.setattr(_background.httpx, "Client", client)
    return job


def run(monkeypatch, *flags):
    monkeypatch.setattr(sys, "argv", [
        "patchling", "edit", "a.txt", "--openai", "--openai-background",
        "--model", "gpt-6.3-astra", "--reasoning-effort", "xhigh",
        "--max_tokens", "6000", "--nobeep", "--nowarn", *flags,
    ])
    return core.main()


def test_drop_during_poll_never_repeats_submission(job, monkeypatch, capsys, tmp_path):
    job.replies.extend([
        ACCEPTED, httpx.ReadTimeout("secret error message"),
        httpx.Response(429, headers={"Retry-After": "12"}), httpx.Response(503), POLLING, FINAL,
    ])
    assert run(monkeypatch, "--apply", "--apply-json", "--local-first") == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["ok"] and receipt["apply"]["changed"] == ["a.txt"]
    assert receipt["generation"] == {"model": "gpt-6.3-astra", "prompt_tokens": 600,
                                     "completion_tokens": 80, "total_tokens": 680}
    assert receipt["repair"]["requests"] == 0
    assert (tmp_path / "a.txt").read_text() == "new\n"
    assert job.now >= 12
    assert [(r.method, str(r.url)) for r in job.requests] == [("POST", BASE)] + [("GET", BASE+"/"+KEY)] * 5
    body = json.loads(job.requests[0].content)
    assert body["background"] is True and body["store"] is False
    assert body["max_output_tokens"] == 6000 and body["reasoning"] == {"effort": "xhigh"}
    assert body["model"] == "gpt-6.3-astra" and "temperature" not in body
    assert "File: a.txt" in body["input"][0]["content"] and body["instructions"]
    assert "tools" not in body
    assert "background_options" not in body and "service_tier" not in body


@pytest.mark.parametrize("status,code", [("completed", 0), ("incomplete", 1)])
def test_generation_preserves_only_reported_cache_counts(job, monkeypatch, capsys, status, code):
    details = {"cached_tokens": 0, "cache_write_tokens": 456, "private": "sensitive"}
    usage = dict(FINAL["usage"], input_tokens_details=details)
    job.replies.extend([ACCEPTED, dict(FINAL, status=status, usage=usage)])
    assert run(monkeypatch, "--openai-completion-window", "2h", "--apply", "--apply-json", "--local-first") == code
    out, err = capsys.readouterr()
    receipt = json.loads(out)
    assert receipt["ok"] is (code == 0)
    assert receipt["generation"] == {
        "model": "gpt-6.3-astra", "prompt_tokens": 600, "completion_tokens": 80, "total_tokens": 680,
        "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 456},
    }
    assert "sensitive" not in out + err
    assert [request.method for request in job.requests] == ["POST", "GET"]


@pytest.mark.parametrize("details", [
    {"cached_tokens": 502, "cache_write_tokens": 99}, {"cached_tokens": -1},
    {"cached_tokens": True}, {"cache_write_tokens": "sensitive"}, {"cache_write_tokens": 4.0},
    {"unknown": 123}, None, [],
])
def test_bad_cache_details_do_not_invalidate_generation(job, monkeypatch, capsys, details):
    job.replies.append(dict(FINAL, usage=dict(FINAL["usage"], input_tokens_details=details)))
    assert run(monkeypatch, "--apply", "--apply-json", "--local-first") == 0
    out, err = capsys.readouterr()
    assert "sensitive" not in out + err
    generation = json.loads(out)["generation"]
    assert "prompt_tokens_details" not in generation
    assert generation["prompt_tokens"] == 600 and generation["total_tokens"] == 680


@pytest.mark.parametrize("window", ["2h", "8h"])
def test_delayed_proposal_uses_standard_and_polls_one_id(job, monkeypatch, tmp_path, capsys, window):
    job.replies.extend([ACCEPTED] * 12 + [httpx.ReadTimeout("lost"), POLLING, FINAL])
    assert run(monkeypatch, "--openai-completion-window", window, "--apply", "--apply-json", "--local-first") == 0
    assert json.loads(capsys.readouterr().out)["repair"]["requests"] == 0
    assert (tmp_path / "a.txt").read_text() == "new\n"
    body = json.loads(job.requests[0].content)
    assert body["background"] is True and body["store"] is False
    assert body["background_options"] == {"completion_window": window}
    assert body["service_tier"] == "default" and "stream" not in body
    assert body["reasoning"] == {"effort": "xhigh"}
    assert job.requests[0].method == "POST"
    assert all(req.method == "GET" and str(req.url) == BASE+"/"+KEY for req in job.requests[1:])
    assert job.times[-2] - job.times[-3] == 60
    assert job.times[-1] - job.times[-2] == 10


@pytest.mark.parametrize("args,deadline", [
    ([], 1800), (["soonest"], 1800), (["2h"], 9000), (["8h"], 30600),
    (["8h", "--generation-timeout", "40"], 40),
])
def test_target_and_provider_deadline_are_independent(job, monkeypatch, capsys, args, deadline):
    job.replies.extend([ACCEPTED, httpx.Response(429, headers={"Retry-After": "60000"})])
    flags = ["--openai-completion-window", *args] if args else []
    assert run(monkeypatch, "--apply", "--apply-json", *flags) == 1
    assert json.loads(capsys.readouterr().out)["generation_error"] == "background_pending"
    assert [req.method for req in job.requests] == ["POST", "GET"] and job.now == deadline
    if deadline == 1800:
        body = json.loads(job.requests[0].content)
        assert "background_options" not in body and "service_tier" not in body


@pytest.mark.parametrize("flags", [
    ["--openai", "--openai-completion-window", "2h"],
    ["--openai-completion-window", "soonest"],
    ["--openai-background", "--openai-completion-window", "8h"],
    ["--openai", "--openai-background", "--openai-completion-window", "3h"],
])
def test_invalid_window_stops_before_filtering(job, monkeypatch, flags):
    monkeypatch.setattr(sys, "argv", ["patchling", "edit", "a.txt", "--call", "--filter-relevant", *flags])
    with pytest.raises(SystemExit) as exc:
        core.main()
    assert exc.value.code == 2 and not job.requests


def test_rejected_window_never_reposts_at_regular_prices(job, monkeypatch, tmp_path):
    job.replies.append(httpx.Response(400, json={"error": {"message": "unsupported window"}}))
    assert run(monkeypatch, "--openai-completion-window", "2h", "--call") == 1
    assert [req.method for req in job.requests] == ["POST"]
    assert not (tmp_path / "diff.patch").exists()


def test_review_file_with_image_and_intermediate_commentary(job, monkeypatch, tmp_path):
    # Use the CLI's existing image encoding path, including MIME type.
    (tmp_path / "a.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    other = dict(MESSAGE, phase="commentary", content=[dict(TEXT, text="analysis omitted")])
    job.replies.append(dict(FINAL, output=[other, dict(MESSAGE, phase="final_answer")]))
    assert run(monkeypatch, "--call", "--image", "a.png") == 0
    assert len(job.requests) == 1
    body = json.loads(job.requests[0].content)
    text, image = body["input"][0]["content"]
    assert text["type"] == "input_text" and "File: a.txt" in text["text"]
    assert image == {"type": "input_image", "image_url": "data:image/png;base64,iVBORw0KGgo="}
    assert (tmp_path / "diff.patch").read_text().strip() == PATCH.strip()
    assert (tmp_path / "a.txt").read_text() == "old\n"


@pytest.mark.parametrize("change", [
    {"status": "failed", "error": {"message": "sensitive"}},
    {"status": "cancelled"}, {"status": "incomplete"},
    {"incomplete_details": {"reason": "max_output_tokens"}},
    {"output": [MESSAGE, {"type": "function_call"}]},
    {"output": [dict(MESSAGE, content=[TEXT, {"type": "refusal"}])]},
    {"output": [dict(MESSAGE, status="incomplete")]},
    {"output": [dict(MESSAGE, phase="commentary")]},
    {"output": [dict(MESSAGE, phase="unrecognized")]},
    {"output": [dict(MESSAGE, content=[TEXT, None])]},
    {"output": [dict(MESSAGE, content="not a list")]},
    {"output": [MESSAGE, 0]},
    {"output": {}},
    {"output": []},
])
def test_incomplete_reply_keeps_usage_but_discards_patch(job, monkeypatch, tmp_path, capsys, change):
    job.replies.extend([ACCEPTED, dict(FINAL, **change)])
    assert run(monkeypatch, "--apply", "--apply-json", "--save-diff", "out.patch") == 1
    out, err = capsys.readouterr()
    receipt = json.loads(out)
    assert not receipt["ok"] and receipt["generation"]["total_tokens"] == 680
    assert receipt["repair"] is None and receipt["apply"] is None
    assert "sensitive" not in out + err and KEY not in out + err
    assert not (tmp_path / "out.patch").exists()
    assert (tmp_path / "a.txt").read_text() == "old\n"


@pytest.mark.parametrize("replies", [
    [dict(ACCEPTED, id="../tasks")],
    [httpx.ConnectError("sensitive")],
    [httpx.Response(307, headers={"Location": "https://elsewhere.example/v1"})],
    [ACCEPTED, dict(FINAL, id="resp_other")],
    [ACCEPTED, httpx.Response(404, text="sensitive")],
    [ACCEPTED, httpx.Response(200, text="sensitive")],
])
def test_never_follows_redirects_or_changed_ids(job, monkeypatch, tmp_path, capsys, replies):
    job.replies.extend(replies)
    assert run(monkeypatch, "--call") == 1
    out, err = capsys.readouterr()
    assert "sensitive" not in out + err and "openai-test-key" not in out + err
    assert len(job.requests) == len(replies)
    assert not (tmp_path / "diff.patch").exists()


@pytest.mark.parametrize("status,headers,seconds", [
    (500, {}, 0), (503, {"Retry-After": "30"}, 30),
    (502, {"Retry-After": "later"}, None), (504, {"Retry-After": "9" * 40}, None),
])
def test_submission_server_error_is_one_post_with_no_proposal(job, monkeypatch, capsys, tmp_path,
                                                              status, headers, seconds):
    job.replies.append(httpx.Response(status, headers=headers, json={"error": {"message": "sensitive"}}))
    assert run(monkeypatch, "--apply", "--apply-json", "--save-diff", "out.patch") == 1
    out, err = capsys.readouterr()
    receipt = json.loads(out)
    assert receipt["ok"] is False and receipt["generation_error"] == "background_submission"
    assert receipt["generation_http_status"] == status and receipt["generation_retry_after"] == seconds
    assert all(receipt[k] is None for k in ("generation", "repair", "apply"))
    assert [req.method for req in job.requests] == ["POST"] and job.now == 0
    assert "sensitive" not in out + err and "openai-test-key" not in out + err
    assert f"HTTP {status}" in err and "unknown" in err
    assert not (tmp_path / "out.patch").exists() and (tmp_path / "a.txt").read_text() == "old\n"


@pytest.mark.parametrize("reply", [
    httpx.Response(429, text="HTTP 500"), httpx.Response(401, text="background_submission"),
    httpx.Response(500, json=ACCEPTED), httpx.Response(503, json={"error": {"response_id": KEY}}),
    httpx.Response(500, json={"usage": FINAL["usage"]}), httpx.Response(500, json=[FINAL]),
    httpx.Response(200, text="HTTP 500 background_submission"),
])
def test_ambiguous_results_or_other_statuses_do_not_signal_a_server_error(job, monkeypatch, capsys, reply):
    job.replies.append(reply)
    assert run(monkeypatch, "--apply", "--apply-json") == 1
    receipt = json.loads(capsys.readouterr().out)
    assert "generation_error" not in receipt and "generation_http_status" not in receipt
    assert [req.method for req in job.requests] == ["POST"]


def test_post_gateway_error_without_json_and_polling_failure_are_distinct(job, monkeypatch, capsys):
    job.replies.append(httpx.Response(502, text="sensitive"))
    assert run(monkeypatch, "--apply", "--apply-json") == 1
    out, err = capsys.readouterr()
    assert "sensitive" not in out + err and json.loads(out)["generation_error"] == "background_submission"
    job.replies.extend([ACCEPTED, httpx.Response(500, text="sensitive")])
    assert run(monkeypatch, "--apply", "--apply-json", "--generation-timeout", "4") == 1
    out, err = capsys.readouterr()
    receipt = json.loads(out)
    assert receipt["generation_error"] == "background_pending" and "generation_http_status" not in receipt
    assert "sensitive" not in out + err and [req.method for req in job.requests] == ["POST", "POST", "GET"]


def test_pending_timeout_is_distinct_from_submission_timeout(job, monkeypatch, capsys):
    job.replies.extend([ACCEPTED, httpx.ReadTimeout("sensitive")])
    assert run(monkeypatch, "--apply", "--apply-json", "--generation-timeout", "4") == 1
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["generation_error"] == "background_pending" and receipt["generation"] is None
    assert job.now == 4 and [req.method for req in job.requests] == ["POST", "GET"]
    job.replies.append(httpx.ConnectTimeout("sensitive"))
    assert run(monkeypatch, "--apply", "--apply-json") == 1
    out, err = capsys.readouterr()
    assert "sensitive" not in out + err and json.loads(out)["generation_error"] == "timeout"
    assert len(job.requests) == 3


def test_option_requires_direct_openai(job, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["patchling", "--openai-background", "--call", "edit", "a.txt"])
    with pytest.raises(SystemExit) as exc:
        core.main()
    assert exc.value.code == 2 and not job.requests


def test_other_model_with_nondefault_temperature(job, monkeypatch):
    job.replies.append(FINAL)
    assert run(monkeypatch, "--call", "--model", "gpt-4.1", "--temperature", "0.6") == 0
    assert json.loads(job.requests[0].content)["temperature"] == 0.6
