"""Run --anthropic through the real Claude client over a local transport."""

import base64
import json
import sys
from types import SimpleNamespace

import anthropic
import httpx2
import pytest

from patchling import _claude, core, gptpatch

PATCH = "--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-old\n+new\n"
REPLY = "```diff\n" + PATCH + "```"
USAGE = {"input_tokens": 100, "cache_creation_input_tokens": 20, "cache_read_input_tokens": 300, "output_tokens": 80}


def sse(text=REPLY, stop="end_turn", *, finished=True, usage=USAGE):
    events = [
        dict(type="message_start", message=dict(
            id="msg_1", type="message", role="assistant", model="claude-sonnet-5-6", content=[],
            stop_reason=None, stop_sequence=None, usage={**usage, "output_tokens": 1})),
        dict(type="content_block_start", index=0, content_block=dict(type="thinking", thinking="", signature="")),
        dict(type="content_block_delta", index=0, delta=dict(type="signature_delta", signature="opaque")),
        dict(type="content_block_stop", index=0),
        dict(type="content_block_start", index=1, content_block=dict(type="text", text="")),
        dict(type="content_block_delta", index=1, delta=dict(type="text_delta", text=text)),
    ]
    if finished:
        events += [
            dict(type="content_block_stop", index=1),
            dict(type="message_delta", delta=dict(stop_reason=stop, stop_sequence=None),
                 usage={"output_tokens": usage["output_tokens"], "output_tokens_details": {"thinking_tokens": 33}}),
            dict(type="message_stop"),
        ]
    body = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
    return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=body)


def refused(status, kind="api_error", message="private provider text"):
    return httpx2.Response(status, headers={"retry-after-ms": "1"},
                           json={"type": "error", "error": {"type": kind, "message": message}})


def sent_key(request):
    """Clients send a key in either header. Nothing else may identify the caller."""
    found = {request.headers.get("x-api-key"), request.headers.get("authorization", "").removeprefix("Bearer ") or None}
    key, = found - {None}
    return key


@pytest.fixture
def claude(tmp_path, monkeypatch, fake_tiktoken):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CLAUDE_API_KEY", "claude-test-key")
    for name, value in dict(
        ANTHROPIC_API_KEY="second-key", ANTHROPIC_AUTH_TOKEN="other-token", ANTHROPIC_BASE_URL="https://elsewhere.example",
        OPENAI_API_KEY="openai-key", PATCHLING_LLM_API_KEY="unrelated-key", PATCHLING_LLM_BASE_URL="https://nano.example",
        PATCHLING_MODEL="unrelated-model", PATCHLING_SMARTAPPLY_MODEL="unrelated-model",
    ).items():
        monkeypatch.setenv(name, value)
    (tmp_path / "a.txt").write_text("old\n")
    state = SimpleNamespace(requests=[], bodies=[], replies=[])
    original = anthropic.Anthropic

    def handle(request):
        assert str(request.url) == "https://api.anthropic.com/v1/messages"
        state.requests.append(request)
        state.bodies.append(json.loads(request.content))
        reply = state.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(anthropic, "Anthropic", lambda **kw: original(
        http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(handle)), **kw))
    return state


def run(monkeypatch, *flags, module=core):
    base = ["edit", "a.txt", "--nobeep", "--nowarn"] if module is core else ["--nobeep"]
    monkeypatch.setattr(sys, "argv", ["patchling", *base, *flags])
    return module.main()


APPLY = ("--anthropic", "--apply", "--apply-json", "--local-first")


def test_generation_streams_from_claude_and_applies_locally(claude, monkeypatch, capsys, tmp_path):
    claude.replies.append(sse())
    assert run(monkeypatch, *APPLY, "--reasoning-effort", "high", "--generation-timeout", "3600") == 0
    assert claude.requests[0].extensions["timeout"]["read"] == _claude.SILENCE_SECONDS
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["ok"] and receipt["repair"]["requests"] == 0
    assert receipt["generation"] == {
        "model": "claude-sonnet-5-6", "prompt_tokens": 420, "completion_tokens": 80, "total_tokens": 500,
        "prompt_tokens_details": {"cached_tokens": 300, "cache_write_tokens": 20},
    }
    assert (tmp_path / "a.txt").read_text() == "new\n"
    body, = claude.bodies
    assert sent_key(claude.requests[0]) == "claude-test-key"
    assert body["model"] == "claude-sonnet-5-6" and body["stream"] is True
    assert body["output_config"] == {"effort": "high"} and body["max_tokens"] == 64000
    assert not {"temperature", "thinking", "reasoning_effort", "tools"} & body.keys()
    assert isinstance(body["system"], str) and body["system"]
    assert [m["role"] for m in body["messages"]] == ["user"] and "File: a.txt" in body["messages"][0]["content"]


def test_images_and_explicit_settings_reach_claude(claude, monkeypatch, tmp_path):
    (tmp_path / "shot.png").write_bytes(b"pixels")
    claude.replies.append(sse())
    assert run(monkeypatch, *APPLY, "--image", "shot.png", "--model", "claude-opus-5-6", "--max_tokens", "128000") == 0
    body, = claude.bodies
    assert body["model"] == "claude-opus-5-6" and body["max_tokens"] == 128000 and "output_config" not in body
    text, image = body["messages"][0]["content"]
    assert text["type"] == "text"
    assert image == {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                                 "data": base64.b64encode(b"pixels").decode()}}


def test_anthropic_key_is_the_alternative_and_no_other_key_is_used(claude, monkeypatch, capsys):
    monkeypatch.setenv("CLAUDE_API_KEY", " ")
    claude.replies.append(sse())
    assert run(monkeypatch, *APPLY) == 0
    assert sent_key(claude.requests[0]) == "second-key"
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    assert run(monkeypatch, *APPLY) == 1
    assert _claude.MISSING_KEY in capsys.readouterr().err and len(claude.requests) == 1


def test_missing_client_is_reported_before_a_request(claude, monkeypatch, capsys):
    monkeypatch.setattr(_claude, "find_spec", lambda name: None)
    assert run(monkeypatch, *APPLY) == 1
    assert "patchling[anthropic]" in capsys.readouterr().err and not claude.requests


@pytest.mark.parametrize("reply,reason", [
    (dict(stop="max_tokens"), "max_tokens"), (dict(stop="refusal"), "refusal"),
    (dict(stop="model_context_window_exceeded"), "model_context_window_exceeded"),
    (dict(finished=False), "None"), (dict(text=" "), "no text"),
])
def test_unfinished_reply_is_never_applied(claude, monkeypatch, capsys, tmp_path, reply, reason):
    claude.replies.append(sse(**reply))
    assert run(monkeypatch, *APPLY, "--diagnostics", "--save-diff", "p.patch") == 1
    out = capsys.readouterr()
    receipt = json.loads(out.out)
    assert receipt["generation_error"] == "incomplete_reply" and reason in out.err
    assert receipt["generation"]["prompt_tokens"] == 420
    assert ("33 of 80 output tokens for thinking" in out.err) == reply.get("finished", True)
    assert (tmp_path / "a.txt").read_text() == "old\n" and not (tmp_path / "p.patch").exists()
    assert len(claude.requests) == 1


@pytest.mark.parametrize("reply,kind,status", [
    (refused(400, "invalid_request_error"), "invalid_request_error", 400),
    (refused(400, "invalid_request_error", "Your credit balance is too low to access the API."), "credit_balance", 400),
    (refused(401, "authentication_error"), "authentication_error", 401),
    (refused(404, "Not a code!"), "api_error", 404),
])
def test_rejected_request_names_the_cause_without_provider_text(claude, monkeypatch, capsys, reply, kind, status):
    claude.replies.append(reply)
    assert run(monkeypatch, *APPLY, "--diagnostics") == 1
    out = capsys.readouterr()
    receipt = json.loads(out.out)
    assert (receipt["generation_error"], receipt["generation_http_status"]) == (kind, status)
    assert receipt["generation"] is None and "private provider text" not in out.err + out.out
    assert "claude-test-key" not in out.err + out.out and len(claude.requests) == 1


def test_busy_responses_are_retried_before_a_reply_starts(claude, monkeypatch, tmp_path):
    claude.replies.extend([refused(529, "overloaded_error"), refused(429, "rate_limit_error"), sse()])
    assert run(monkeypatch, *APPLY) == 0
    assert len(claude.requests) == 3 and (tmp_path / "a.txt").read_text() == "new\n"


def test_deadline_covers_a_reply_that_keeps_streaming(claude, monkeypatch, capsys, tmp_path):
    clock = iter(range(0, 1000, 40))
    monkeypatch.setattr(_claude, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    claude.replies.append(sse())
    assert run(monkeypatch, *APPLY, "--diagnostics", "--generation-timeout", "60") == 1
    assert json.loads(capsys.readouterr().out)["generation_error"] == "timeout"
    assert len(claude.requests) == 1 and (tmp_path / "a.txt").read_text() == "old\n"


def test_apply_command_sends_merges_to_claude_with_their_own_settings(claude, monkeypatch, capsys, tmp_path):
    (tmp_path / "edit.patch").write_text(PATCH)
    claude.replies.append(sse("```\nnew\n```"))
    assert run(monkeypatch, "edit.patch", "--anthropic", "--model-first", "--reasoning-effort", "low", "--apply-json",
               module=gptpatch) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["repair"]["model"] == "claude-sonnet-5-6"
    assert receipt["repair"]["requests"] == receipt["repair"]["with_usage"] == 1
    assert receipt["repair"]["prompt_tokens"] == 420
    body, = claude.bodies
    assert body["output_config"] == {"effort": "low"} and "temperature" not in body
    assert body["max_tokens"] > _claude.REPAIR_THINKING_TOKENS
    assert (tmp_path / "a.txt").read_text() == "new\n"


def test_checkpoint_pins_claude_for_pending_repairs(claude, monkeypatch, capsys, tmp_path):
    (tmp_path / "a.txt").write_text("begin\nlocal_value\nold_b\nmiddle\nold_c\nlast\n")
    patch = ("--- a/a.txt\n+++ b/a.txt\n@@ -1,6 +1,6 @@\n begin\n stale_value\n-old_b\n+new_b\n middle\n"
             "-old_c\n+new_c\n last\n")
    claude.replies.append(sse("```diff\n" + patch + "```"))
    saved = tmp_path.parent / (tmp_path.name + "-run")
    assert run(monkeypatch, *APPLY, "--recovery-dir", str(saved)) == 1
    manifest = (saved / "manifest.json").read_text()
    settings = json.loads(manifest)["repair_settings"]
    assert settings["anthropic"] is True and settings["openai"] is False
    assert settings["model"] == "claude-sonnet-5-6" and "claude-test-key" not in manifest

    resume = ("--resume", str(saved), "--repair-pending", "--apply-json")
    capsys.readouterr()
    assert run(monkeypatch, *resume, "--openai", module=gptpatch) == 1
    assert "repair_provider_changed" in capsys.readouterr().err and len(claude.requests) == 1
    claude.replies.append(sse("```\nbegin\nlocal_value\nnew_b\nmiddle\nnew_c\nlast\n```"))
    assert run(monkeypatch, *resume, module=gptpatch) == 0
    assert len(claude.requests) == 2 and claude.bodies[1]["model"] == "claude-sonnet-5-6"
    assert claude.bodies[1]["max_tokens"] > _claude.REPAIR_THINKING_TOKENS
    # Claude copies a blank line shown before the fence, which the literal check refuses.
    assert "\nlast\n```\n" in claude.bodies[1]["messages"][0]["content"]
    assert (tmp_path / "a.txt").read_text() == "begin\nlocal_value\nnew_b\nmiddle\nnew_c\nlast\n"


@pytest.mark.parametrize("flags", [
    ("--openai",), ("--temperature", "0.2"), ("--anthropic_budget_tokens", "2000"), ("--filter-relevant",),
    ("--reasoning-effort", "none"), ("--apply-reasoning-effort", "minimal"),
])
def test_settings_claude_rejects_stop_before_a_request(claude, monkeypatch, flags):
    with pytest.raises(SystemExit) as stopped:
        run(monkeypatch, *APPLY, *flags)
    assert stopped.value.code == 2 and not claude.requests
