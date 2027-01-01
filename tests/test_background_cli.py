"""Exercise the CLI generation transport with one POST and retriable reads."""

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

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


@pytest.fixture
def checkpoint(job, monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "trust"))
    return tmp_path / "run"


def start_job(monkeypatch, *args):
    return run(monkeypatch, "--apply", "--recovery-dir", "run", "--diagnostics", *args)


def inspect_job(monkeypatch, capsys, mode="--status", *flags, code=0):
    from patchling import gptpatch

    monkeypatch.setattr(sys, "argv", ["patchling-apply", mode, "run", *flags])
    status = gptpatch.main()
    out, err = capsys.readouterr()
    assert status == code, (out, err)
    assert all(s not in out + err for s in (KEY, "openai-test-key", "unrelated-secret", "sensitive",
                                             "old\n", "new\n", "assistant output"))
    result = json.loads(out)
    assert result["ok"] is (code == 0)
    assert result["version"] == 2 and result["apply"] is None
    return result


def interrupt(job, monkeypatch, capsys, *flags):
    job.replies.append(ACCEPTED)
    with monkeypatch.context() as patch:
        def stop(_):
            raise KeyboardInterrupt

        patch.setattr(_background.time, "sleep", stop)
        with pytest.raises(KeyboardInterrupt):
            start_job(monkeypatch, *flags)
    out, err = capsys.readouterr()
    assert KEY not in out + err
    assert json.loads(out)["background"]["status"] == "accepted"


def test_reconnect_after_acceptance_is_get_only_and_idempotent(
        checkpoint, job, monkeypatch, capsys, tmp_path):
    from patchling import gptpatch

    interrupt(job, monkeypatch, capsys, "--openai-completion-window", "2h")
    manifest = checkpoint / "manifest.json"
    state = json.loads(manifest.read_bytes())
    record = state["background"]
    assert record["response_id"] == KEY and record["phase"] == "generation"
    assert record["started_at"] and len(record["request_sha256"]) == 64
    assert record["completion_window"] == "2h"
    assert all(fragment not in manifest.read_text() for fragment in (
        "openai-test-key", "unrelated-secret", "File: a.txt", "old\\n", "Authorization"))
    assert not (manifest.stat().st_mode & 0o077)
    assert not (checkpoint.stat().st_mode & 0o077)
    before = manifest.stat().st_mtime_ns
    with monkeypatch.context() as patch:
        patch.delenv("OPENAI_API_KEY")
        info = inspect_job(patch, capsys)
        assert info["background"]["can_reconnect"]
        assert info["recovery"]["unknown"] == 1
        assert "inputs" not in info["background"]
        no_key = inspect_job(patch, capsys, "--reconnect", code=1)
        assert no_key["errors"][0]["reason"] == "missing_provider_key"
    assert manifest.stat().st_mtime_ns == before
    assert [r.method for r in job.requests] == ["POST"]
    job.replies.extend([httpx.ReadTimeout("sensitive"), POLLING, dict(
        FINAL, usage={**FINAL["usage"], "input_tokens_details": {"cached_tokens": 254}})])
    result = inspect_job(monkeypatch, capsys, "--reconnect")
    assert result["background"]["status"] == "completed"
    assert result["generation"]["prompt_tokens_details"] == {"cached_tokens": 254}
    assert result["recovery"]["generations"] == 1 and result["recovery"]["generation_tokens"] == 680
    assert result["recovery"]["unknown"] == 0
    assert KEY not in manifest.read_text()
    assert (checkpoint / "proposal.patch").read_text().strip() == PATCH.strip()
    assert (tmp_path / "a.txt").read_text() == "old\n"
    unchanged = {p: p.stat().st_mtime_ns for p in checkpoint.iterdir()}
    assert inspect_job(monkeypatch, capsys, "--reconnect")["recovery"] == result["recovery"]
    assert unchanged == {p: p.stat().st_mtime_ns for p in checkpoint.iterdir()}
    assert [r.method for r in job.requests] == ["POST", "GET", "GET", "GET"]
    assert all(str(r.url) == BASE + "/" + KEY and not r.content for r in job.requests[1:])
    monkeypatch.setattr(sys, "argv", ["patchling-apply", "--resume", "run", "--local-only", "--diagnostics"])
    assert gptpatch.main() == 0
    assert (tmp_path / "a.txt").read_text() == "new\n"
    assert json.loads(capsys.readouterr().out)["recovery"] == result["recovery"]


def test_read_status_during_poll(checkpoint, job, monkeypatch, capsys):
    from patchling._journal import Journal

    interrupt(job, monkeypatch, capsys)
    with Journal("run", ".", resume=True).open():
        assert inspect_job(monkeypatch, capsys)["background"]["status"] == "accepted"
        assert inspect_job(monkeypatch, capsys, "--reconnect", code=1)["errors"] == [{"reason": "recovery_busy"}]


def test_resume_points_to_accepted_job_without_using_transport(checkpoint, job, monkeypatch, capsys):
    interrupt(job, monkeypatch, capsys)
    report = inspect_job(monkeypatch, capsys, "--resume", "--diagnostics", "--repair-pending", code=1)
    assert report["errors"] == [{"reason": "background_pending"}]
    assert report["background"]["can_reconnect"]
    assert report["recovery"]["generations"] == 1
    assert [req.method for req in job.requests] == ["POST"]


def test_hard_exit_before_first_poll(checkpoint, job, monkeypatch, capsys):
    # No exception handling, context manager or finally block in the child can
    # rescue a handle which was not already committed at the first poll.
    child = """
import os, time
from pathlib import Path
from types import SimpleNamespace
import httpx
from patchling import _background, core

def dispatch(request):
    with Path('requests').open('a') as log:
        print(request.method, file=log)
    return httpx.Response(200, json={'status': 'queued', 'id': 'resp_1-def'})

client = httpx.Client
httpx.Client = lambda **kw: client(transport=httpx.MockTransport(dispatch), **kw)
core._get_token_encoding = lambda: None
_background.time = SimpleNamespace(monotonic=time.monotonic, sleep=lambda _: os._exit(78))
raise SystemExit(core.main())
"""
    env = dict(os.environ, PYTHONPATH=str(Path(core.__file__).resolve().parents[1]))
    child_run = subprocess.run(
        [sys.executable, "-c", child, "edit", "a.txt", "--openai", "--openai-background", "--apply",
         "--model", "gpt-6.3-astra", "--recovery-dir", "run", "--diagnostics", "--nobeep", "--nowarn"],
        capture_output=True, text=True, timeout=30, env=env,
    )
    assert child_run.returncode == 78, child_run.stderr
    assert KEY not in child_run.stdout + child_run.stderr
    assert Path("requests").read_text() == "POST\n"
    assert inspect_job(monkeypatch, capsys)["background"]["can_reconnect"]
    job.replies.append(FINAL)
    for _ in range(2):
        receipt = inspect_job(monkeypatch, capsys, "--reconnect")
        assert receipt["recovery"]["generation_tokens"] == 680
        assert receipt["recovery"]["generations"] == 1
    assert [r.method for r in job.requests] == ["GET"]
    assert Path("a.txt").read_text() == "old\n"


@pytest.mark.parametrize("reply", [httpx.ReadTimeout("sensitive"), httpx.ConnectError("sensitive"),
                                   httpx.Response(500, json={"error": {"message": "sensitive"}}),
                                   dict(ACCEPTED, id="../sensitive")])
def test_unconfirmed_never_resubmits(checkpoint, job, monkeypatch, capsys, reply):
    job.replies.append(reply)
    assert start_job(monkeypatch) == 1
    out, err = capsys.readouterr()
    assert "sensitive" not in out + err
    info = inspect_job(monkeypatch, capsys)["background"]
    assert info["status"] == "submission_uncertain" and not info["can_reconnect"]
    assert inspect_job(monkeypatch, capsys, "--reconnect", code=1)["recovery"]["unknown"] == 1
    assert [r.method for r in job.requests] == ["POST"]


@pytest.mark.parametrize(("reply", "status", "tokens"), [
    (httpx.Response(410, text="sensitive"), "expired", 0),
    (dict(FINAL, status="failed", error={"message": "sensitive"}), "failed", 680),
    (dict(FINAL, status="cancelled"), "failed", 680),
    (dict(FINAL, status="incomplete"), "failed", 680),
    (dict(FINAL, output=[dict(MESSAGE, content=[dict(TEXT, text="sensitive")])]), "failed", 680),
])
def test_terminal_response_is_not_retried(checkpoint, job, monkeypatch, capsys, reply, status, tokens):
    interrupt(job, monkeypatch, capsys)
    job.replies.append(reply)
    for _ in range(2):
        record = inspect_job(monkeypatch, capsys, "--reconnect", code=1)
        assert record["background"]["status"] == status
        assert not record["background"]["can_reconnect"]
        assert record["recovery"]["generation_tokens"] == tokens
    assert [r.method for r in job.requests] == ["POST", "GET"]
    assert not (checkpoint / "proposal.patch").exists()
    assert "sensitive" not in (checkpoint / "manifest.json").read_text()


def test_reconnect_survives_transient_errors_and_rejects_changed_id(checkpoint, job, monkeypatch, capsys):
    interrupt(job, monkeypatch, capsys)
    job.replies.extend([httpx.Response(503), dict(FINAL, id="resp_different"),
                        httpx.Response(302, headers={"Location": "https://elsewhere.example"}), FINAL])
    for reason in ("background_pending", "retrieval_failed", "retrieval_failed"):
        record = inspect_job(monkeypatch, capsys, "--reconnect", "--generation-timeout", "1", code=1)
        assert record["errors"][0]["reason"] == reason
        assert record["background"]["can_reconnect"]
    assert inspect_job(monkeypatch, capsys, "--reconnect")["background"]["status"] == "completed"
    assert [r.method for r in job.requests] == ["POST"] + ["GET"] * 4
    assert all(str(r.url) == BASE + "/" + KEY for r in job.requests[1:])


def test_retrieved_proposal_is_bound_to_original_tree(checkpoint, job, monkeypatch, capsys, tmp_path):
    from patchling import gptpatch

    interrupt(job, monkeypatch, capsys)
    (tmp_path / "a.txt").write_text("changed\n")
    job.replies.append(FINAL)
    for _ in range(2):
        record = inspect_job(monkeypatch, capsys, "--reconnect", code=1)
        assert record["errors"][0]["reason"] == "stale_write"
        assert record["recovery"]["generation_tokens"] == 680
    assert (checkpoint / "proposal.patch").read_text().strip() == PATCH.strip()
    monkeypatch.setattr(sys, "argv", ["patchling-apply", "--resume", "run", "--local-only", "--diagnostics"])
    assert gptpatch.main() == 1
    assert (tmp_path / "a.txt").read_text() == "changed\n"
    assert [r.method for r in job.requests] == ["POST", "GET"]


def test_tampered_handle_is_not_used(checkpoint, job, monkeypatch, capsys):
    interrupt(job, monkeypatch, capsys)
    manifest = checkpoint / "manifest.json"
    manifest.write_bytes(manifest.read_bytes().replace(KEY.encode(), b"resp_replaced"))
    for mode in ("--status", "--reconnect"):
        assert inspect_job(monkeypatch, capsys, mode, code=1)["errors"] == [{"reason": "invalid_manifest"}]
    assert [r.method for r in job.requests] == ["POST"]


@pytest.mark.parametrize("extra", [
    ["--repair-pending"], ["--validate", '["run"]'], ["--local-only"], ["--check"], ["--verbose"],
    ["--repair"], ["--local-first"], ["--model-first"], ["--dumb"], ["--model", "other"], ["--openai"], ["--anthropic"],
    ["--recovery-dir", "other"], ["--smart-match"], ["--anchored-context"], ["--max_tokens", "9"], ["--status", "run"],
    ["--diagnostic-excerpts", "out"], ["--diff", PATCH], ["--resume", "another"],
    ["--generation-timeout", "nan"], ["--generation-timeout", "0"],
])
def test_reconnect_has_no_apply_or_spending_flags(job, monkeypatch, extra):
    from patchling import gptpatch

    monkeypatch.setattr(sys, "argv", ["patchling-apply", "--reconnect", "run", *extra])
    with pytest.raises(SystemExit):
        gptpatch.main()
    assert not job.requests


@pytest.mark.parametrize("target", ["a.txt", "other.txt"])
def test_reconnect_validator_correction_preserves_scope_and_budget(
        checkpoint, job, monkeypatch, capsys, tmp_path, target):
    from patchling import gptpatch

    correction = PATCH.replace("a.txt", target).replace("-old", "-new").replace("+new", "+final")
    corrected = dict(FINAL, output=[dict(MESSAGE, content=[dict(TEXT, text=TEXT["text"].replace(PATCH, correction))])])
    command = json.dumps([sys.executable, "-c", "import sys; sys.exit(1)"])
    job.replies.append(dict(FINAL, id="resp_first"))
    interrupt(job, monkeypatch, capsys, "--validate", command, "--corrections", "1")
    assert (tmp_path / "a.txt").read_text() == "new\n"
    assert inspect_job(monkeypatch, capsys)["background"]["phase"] == "correction"
    job.replies.append(corrected)
    status = int(target != "a.txt")
    record = inspect_job(monkeypatch, capsys, "--reconnect", code=status)
    assert record["recovery"]["generations"] == 2
    assert record["recovery"]["generation_tokens"] == 1360
    assert inspect_job(monkeypatch, capsys, "--reconnect", code=status)["recovery"] == record["recovery"]
    assert [r.method for r in job.requests] == ["POST", "POST", "GET"]
    assert (tmp_path / "a.txt").read_text() == "new\n"
    if status:
        assert record["errors"][0]["reason"] == "correction_out_of_scope"
        assert not (checkpoint / "correction.patch").exists()
    else:
        assert (checkpoint / "correction.patch").read_text().strip() == correction.strip()
        monkeypatch.setattr(sys, "argv", ["patchling-apply", "--resume", "run", "--local-only",
                                          "--diagnostics", "--validate", json.dumps([sys.executable, "-c", "pass"])])
        assert gptpatch.main() == 0
        assert (tmp_path / "a.txt").read_text() == "final\n"
        assert json.loads(capsys.readouterr().out)["recovery"] == record["recovery"]
    assert not (tmp_path / "other.txt").exists()


def test_reconnect_orphaned_private_patch_is_checked(checkpoint, job, monkeypatch, capsys):
    from patchling._journal import publish

    interrupt(job, monkeypatch, capsys)
    job.replies.append(FINAL)
    publish(checkpoint / "proposal.patch", PATCH.encode())
    assert inspect_job(monkeypatch, capsys, "--reconnect")["recovery"]["generation_tokens"] == 680
    assert [r.method for r in job.requests] == ["POST", "GET"]


def test_wrong_account_does_not_lose_the_job(checkpoint, job, monkeypatch, capsys):
    """OpenAI answers 404 for a response of another account, so that answer must not drop the ID."""
    interrupt(job, monkeypatch, capsys)
    job.replies.extend([httpx.Response(404, text="sensitive"), httpx.Response(401, text="sensitive"), FINAL])
    for reason in ("background_unavailable", "retrieval_failed"):
        record = inspect_job(monkeypatch, capsys, "--reconnect", code=1)
        assert record["errors"] == [{"reason": reason}] and record["background"]["can_reconnect"]
    assert inspect_job(monkeypatch, capsys, "--reconnect")["background"]["status"] == "completed"
    assert [r.method for r in job.requests] == ["POST", "GET", "GET", "GET"]


def test_rejected_submission_is_not_an_open_job(checkpoint, job, monkeypatch, capsys):
    job.replies.append(httpx.Response(400, text="sensitive"))
    assert start_job(monkeypatch) == 1
    assert "sensitive" not in "".join(capsys.readouterr())
    record = inspect_job(monkeypatch, capsys)
    assert record["background"]["status"] == "failed" and record["recovery"]["unknown"] == 0
    assert inspect_job(monkeypatch, capsys, "--reconnect", code=1)["errors"] == [{"reason": "background_failed"}]
    assert [r.method for r in job.requests] == ["POST"]


def test_reply_without_a_diff_is_final(checkpoint, job, monkeypatch, capsys):
    prose = dict(FINAL, output=[dict(MESSAGE, content=[dict(TEXT, text="sensitive")])])
    job.replies.extend([ACCEPTED, prose])
    assert start_job(monkeypatch) == 1
    capsys.readouterr()
    assert inspect_job(monkeypatch, capsys)["background"]["status"] == "failed"
    assert KEY not in (checkpoint / "manifest.json").read_text()


@pytest.mark.parametrize("name, reason", [("other.txt", None), ("a.txt", "stale_write")])
def test_only_an_edited_file_has_to_be_unchanged(checkpoint, job, monkeypatch, capsys, tmp_path, name, reason):
    """The same rule as for a run that was not interrupted."""
    (tmp_path / "other.txt").write_text("first\n")
    job.replies.append(ACCEPTED)
    with monkeypatch.context() as patch:
        patch.setattr(_background.time, "sleep", lambda _: (_ for _ in ()).throw(KeyboardInterrupt))
        patch.setattr(sys, "argv", ["patchling", "edit", "a.txt", "other.txt", "--openai", "--openai-background",
                                    "--model", "gpt-6.3-astra", "--nobeep", "--nowarn", "--apply",
                                    "--recovery-dir", "run", "--diagnostics"])
        with pytest.raises(KeyboardInterrupt):
            core.main()
    capsys.readouterr()
    assert set(json.loads((checkpoint / "manifest.json").read_text())["background"]["inputs"]) == {"a.txt", "other.txt"}
    (tmp_path / name).write_text("second\n")
    job.replies.append(FINAL)
    record = inspect_job(monkeypatch, capsys, "--reconnect", code=int(bool(reason)))
    assert [error["reason"] for error in record["errors"]] == ([reason] if reason else [])


def test_reconnect_never_edits_a_file_the_author_did_not_see(checkpoint, job, monkeypatch, capsys, tmp_path):
    (tmp_path / "b.txt").write_text("old\n")
    interrupt(job, monkeypatch, capsys)
    text = TEXT["text"].replace("a.txt", "b.txt")
    job.replies.append(dict(FINAL, output=[dict(MESSAGE, content=[dict(TEXT, text=text)])]))
    for _ in range(2):
        record = inspect_job(monkeypatch, capsys, "--reconnect", code=1)
        assert record["errors"] == [{"reason": "unsafe_target"}]
    assert (tmp_path / "b.txt").read_text() == "old\n"
    assert [r.method for r in job.requests] == ["POST", "GET"]


def test_no_key_prompt_or_source_reaches_the_checkpoint_of_an_open_job(checkpoint, job, monkeypatch, capsys):
    interrupt(job, monkeypatch, capsys)
    inspect_job(monkeypatch, capsys)
    saved = b"".join(path.read_bytes() for path in checkpoint.iterdir())
    for text in (b"openai-test-key", b"unrelated-secret", b"Bearer", b"Content:", b"old"):
        assert text not in saved
    job.replies.append(FINAL)
    inspect_job(monkeypatch, capsys, "--reconnect")
    saved = b"".join(path.read_bytes() for path in checkpoint.iterdir())
    for text in (b"openai-test-key", b"unrelated-secret", b"Bearer", KEY.encode()):
        assert text not in saved


@pytest.mark.parametrize("failing, sent", [("submission_uncertain", []), ("accepted", ["POST"])])
def test_failed_save_stops_the_run(checkpoint, job, monkeypatch, capsys, failing, sent):
    from patchling import _journal

    save = _journal.Journal.save

    def full_disk(journal):
        if journal.data.get("background", {}).get("status") == failing:
            raise OSError("disk full")
        save(journal)

    job.replies.append(ACCEPTED)
    with monkeypatch.context() as patch:
        patch.setattr(_journal.Journal, "save", full_disk)
        assert start_job(monkeypatch) == 1
    out, err = capsys.readouterr()
    receipt = json.loads(out)
    assert not receipt["ok"] and receipt["errors"] and receipt["apply"] is None
    assert KEY not in out + err and ("saving its ID failed" in err) is bool(sent)
    assert [r.method for r in job.requests] == sent
    assert (Path("a.txt")).read_text() == "old\n"


def test_deadline_names_the_command_that_continues(checkpoint, job, monkeypatch, capsys):
    job.replies.extend([ACCEPTED, httpx.Response(503)])
    assert start_job(monkeypatch, "--generation-timeout", "3") == 1
    out, err = capsys.readouterr()
    receipt = json.loads(out)
    assert receipt["generation_error"] == "background_pending" and receipt["background"]["can_reconnect"]
    assert "patchling-apply --reconnect run" in err
    job.replies.append(FINAL)
    assert inspect_job(monkeypatch, capsys, "--reconnect")["background"]["status"] == "completed"
    assert [r.method for r in job.requests] == ["POST", "GET", "GET"]


def test_checkpoint_without_a_background_job(checkpoint, job, monkeypatch, capsys):
    from patchling import gptpatch

    monkeypatch.setattr(sys, "argv", ["patchling-apply", "--recovery-dir", "run", "--diff", PATCH])
    assert gptpatch.main() == 0
    capsys.readouterr()
    for mode in ("--status", "--reconnect"):
        assert inspect_job(monkeypatch, capsys, mode, code=1)["errors"] == [{"reason": "no_background_job"}]
    assert not job.requests


def test_job_belongs_to_its_project(checkpoint, job, monkeypatch, capsys, tmp_path):
    interrupt(job, monkeypatch, capsys)
    (tmp_path / "elsewhere").mkdir()
    record = inspect_job(monkeypatch, capsys, "--reconnect", "--project-dir", "elsewhere", code=1)
    assert record["errors"] == [{"reason": "invalid_manifest"}]
    assert [r.method for r in job.requests] == ["POST"]


UNREADABLE = [
    {"id": KEY}, *({**FINAL, "status": status} for status in (None, "cancelling", ["queued"], {}, 1)),
    *({**FINAL, "output": output} for output in (
        None, [], {}, [None], [MESSAGE, 0], [{"text": "x"}], [dict(MESSAGE, content=None)], [dict(MESSAGE, role=None)],
        [dict(MESSAGE, status="in_progress")], [dict(MESSAGE, phase="later")], [dict(MESSAGE, content=[None])],
        [dict(MESSAGE, content=[{"type": "output_text"}])])),
    {**FINAL, "error": "sensitive"},
]


@pytest.mark.parametrize("reply", UNREADABLE)
def test_an_unreadable_reply_never_drops_the_paid_job(checkpoint, job, monkeypatch, capsys, reply):
    job.replies.extend([ACCEPTED, reply])
    assert start_job(monkeypatch) == 1
    out, err = capsys.readouterr()
    receipt = json.loads(out)
    assert receipt["background"]["status"] == "accepted" and receipt["recovery"]["unknown"] == 1
    assert "patchling-apply --reconnect run" in err and "sensitive" not in out + err and KEY not in out + err
    job.replies.extend([reply, FINAL])
    record = inspect_job(monkeypatch, capsys, "--reconnect", code=1)
    assert record["errors"] == [{"reason": "retrieval_failed"}] and record["background"]["can_reconnect"]
    record = inspect_job(monkeypatch, capsys, "--reconnect")
    assert record["background"]["status"] == "completed"
    assert record["recovery"]["generation_tokens"] == 680 and record["recovery"]["unknown"] == 0
    assert [r.method for r in job.requests] == ["POST", "GET", "GET", "GET"]


@pytest.mark.parametrize("change", [
    {"status": "failed"}, {"status": "cancelled"}, {"status": "incomplete"}, {"error": {"code": "x"}},
    {"incomplete_details": {"reason": "max_output_tokens"}}, {"output": [{"type": "reasoning"}]},
    {"output": [MESSAGE, {"type": "function_call"}]}, {"output": [dict(MESSAGE, status="incomplete")]},
    {"output": [dict(MESSAGE, content=[TEXT, {"type": "refusal"}])]}, {"output": [dict(MESSAGE, phase="commentary")]},
])
def test_a_readable_answer_without_a_proposal_is_final(checkpoint, job, monkeypatch, capsys, change):
    interrupt(job, monkeypatch, capsys)
    job.replies.append({**FINAL, **change})
    for _ in range(2):
        record = inspect_job(monkeypatch, capsys, "--reconnect", code=1)
        assert record["errors"] == [{"reason": "background_failed"}] and not record["background"]["can_reconnect"]
    assert KEY not in (checkpoint / "manifest.json").read_text()
    assert [r.method for r in job.requests] == ["POST", "GET"]


@pytest.mark.parametrize("diagnostics", [True, False])
def test_an_open_correction_names_the_command_that_continues(checkpoint, job, monkeypatch, capsys, diagnostics):
    command = json.dumps([sys.executable, "-c", "import sys; sys.exit(1)"])
    flags = ["--apply", "--recovery-dir", "run", "--validate", command, "--corrections", "1",
             "--generation-timeout", "3", *(["--diagnostics"] if diagnostics else [])]
    job.replies.extend([dict(FINAL, id="resp_first"), ACCEPTED, httpx.Response(503)])
    assert run(monkeypatch, *flags) == 1
    out, err = capsys.readouterr()
    assert "patchling-apply --reconnect run" in (err if diagnostics else out)
    assert inspect_job(monkeypatch, capsys)["background"]["can_reconnect"]
    assert [r.method for r in job.requests] == ["POST", "POST", "GET"]


def test_interrupting_the_wait_names_the_command_that_continues(checkpoint, job, monkeypatch, capsys):
    def stop(_):
        raise KeyboardInterrupt

    job.replies.append(ACCEPTED)
    monkeypatch.setattr(_background.time, "sleep", stop)
    with pytest.raises(KeyboardInterrupt):
        start_job(monkeypatch)
    assert "patchling-apply --reconnect run" in capsys.readouterr().err


@pytest.mark.parametrize("status", [302, 307, 408])
def test_a_proxy_answer_does_not_prove_that_nothing_was_submitted(checkpoint, job, monkeypatch, capsys, status):
    job.replies.append(httpx.Response(status, headers={"Location": "https://elsewhere.example"}, text="sensitive"))
    assert start_job(monkeypatch) == 1
    assert "sensitive" not in "".join(capsys.readouterr())
    record = inspect_job(monkeypatch, capsys)
    assert record["background"]["status"] == "submission_uncertain" and record["recovery"]["unknown"] == 1
    assert [r.method for r in job.requests] == ["POST"]


@pytest.mark.parametrize("edit, reason", [(None, None), ("changed\n", "stale_write")])
@pytest.mark.parametrize("first_run", [False, True])
def test_a_full_disk_while_saving_sources_can_be_repeated(
        checkpoint, job, monkeypatch, capsys, tmp_path, first_run, edit, reason):
    from patchling import _journal, gptpatch

    publish = _journal.publish

    def full_disk(path, data, **options):
        if path.suffix == ".txt":
            raise OSError("disk full")
        publish(path, data, **options)

    if not first_run:
        interrupt(job, monkeypatch, capsys)
    job.replies.extend([ACCEPTED, FINAL] if first_run else [FINAL])
    with monkeypatch.context() as patch:
        patch.setattr(_journal, "publish", full_disk)
        if first_run:
            assert start_job(patch) == 1
            out, err = capsys.readouterr()
            record = json.loads(out)
        else:
            record = inspect_job(patch, capsys, "--reconnect", code=1)
            assert inspect_job(patch, capsys, "--reconnect", code=1)["errors"] == record["errors"]
    assert record["errors"] == [{"reason": "preflight_interrupted"}]
    resumed = inspect_job(monkeypatch, capsys, "--resume", "--local-only", "--diagnostics", code=1)
    assert resumed["errors"] == [{"reason": "background_pending"}]
    assert inspect_job(monkeypatch, capsys)["background"]["can_reconnect"]
    if edit:
        (tmp_path / "a.txt").write_text(edit)
    sent = len(job.requests)
    monkeypatch.delenv("OPENAI_API_KEY")  # The proposal is here already. Nothing is read again.
    record = inspect_job(monkeypatch, capsys, "--reconnect", code=int(bool(reason)))
    assert [error["reason"] for error in record["errors"]] == ([reason] if reason else [])
    assert record["recovery"]["generation_tokens"] == 680 and not record["background"]["can_reconnect"]
    assert len(job.requests) == sent
    monkeypatch.setattr(sys, "argv", ["patchling-apply", "--resume", "run", "--local-only", "--diagnostics"])
    assert gptpatch.main() == int(bool(reason))
    assert (tmp_path / "a.txt").read_text() == (edit or "new\n")


def test_a_full_disk_while_saving_sources_of_a_correction(checkpoint, job, monkeypatch, capsys, tmp_path):
    from patchling import _journal, gptpatch

    correction = PATCH.replace("-old", "-new").replace("+new", "+final")
    command = json.dumps([sys.executable, "-c", "import sys; sys.exit(1)"])
    job.replies.append(dict(FINAL, id="resp_first"))
    interrupt(job, monkeypatch, capsys, "--validate", command, "--corrections", "1")
    job.replies.append(dict(FINAL, output=[dict(MESSAGE, content=[dict(TEXT, text=f"```diff\n{correction}```")])]))

    def full_disk(journal, text):
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(_journal.Journal, "snapshot", full_disk)
        record = inspect_job(patch, capsys, "--reconnect", code=1)
    assert record["errors"] == [{"reason": "preflight_interrupted"}]
    record = inspect_job(monkeypatch, capsys, "--reconnect")
    assert record["recovery"]["generations"] == 2 and record["recovery"]["generation_tokens"] == 1360
    assert [r.method for r in job.requests] == ["POST", "POST", "GET"]
    monkeypatch.setattr(sys, "argv", ["patchling-apply", "--resume", "run", "--local-only", "--diagnostics",
                                      "--validate", json.dumps([sys.executable, "-c", "pass"])])
    assert gptpatch.main() == 0
    assert (tmp_path / "a.txt").read_text() == "final\n"
