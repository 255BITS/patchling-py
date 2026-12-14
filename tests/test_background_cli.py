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
    job = SimpleNamespace(now=0, requests=[], replies=[])
    clock = SimpleNamespace(monotonic=lambda: job.now, sleep=lambda t: setattr(job, "now", job.now + t))
    monkeypatch.setattr(_background, "time", clock)
    original = httpx.Client

    def handle(request):
        assert request.headers["authorization"] == "Bearer openai-test-key"
        assert b"unrelated-secret" not in request.content
        job.requests.append(request)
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
