"""Check the real CLI and the SDK's serialized request without network access."""
import json
import sys

import httpx
import openai
import pytest

from patchling import core, gptpatch

PATCH = "--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-old\n+new\n"


@pytest.fixture
def wire(monkeypatch, tmp_path, fake_tiktoken):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.txt").write_text("old\n")
    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "selected")
    requests = []

    def respond(request):
        expected_key = "openai-key" if request.url.host == "api.openai.com" else "selected"
        assert request.headers["authorization"] == "Bearer " + expected_key
        body = json.loads(request.content)
        requests.append((str(request.url), body))
        if body["messages"][1]["content"].startswith("File: a.txt\nFile contents:"):
            text = "new\n"
        elif body["model"] == "gpt-6-luna" and body.get("reasoning_effort") == "none":
            text = "yes"
        else:
            text = f"```diff\n{PATCH}```"
        return httpx.Response(200, json={
            "id": "mock", "model": body["model"], "object": "chat.completion", "created": 1,
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": text}}],
        })

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        monkeypatch.setattr(core, "OpenAI", lambda **opts: openai.OpenAI(http_client=http, **opts))
        yield requests


def test_filter_generation_and_apply_do_not_share_effort(monkeypatch, wire, tmp_path):
    for name in ("LLM_BASE_URL", "SMARTAPPLY_BASE_URL"):
        monkeypatch.setenv("PATCHLING_" + name, "https://other.test/v1")
    monkeypatch.setenv("PATCHLING_SMARTAPPLY_API_KEY", "other")
    monkeypatch.setattr(sys, "argv", [
        "patchling", "edit", "a.txt", "--openai", "--apply", "--model-first", "--nobeep", "--max_tokens", "8000",
        "--filter-relevant", "--filter-model", "gpt-6-luna", "--filter-reasoning-effort", "none",
        "--model", "gpt-6.3-astra", "--reasoning-effort", "xhigh",
        "--applymodel", "gpt-6-luna", "--apply-reasoning-effort", "low",
    ])
    assert core.main() == 0
    assert (tmp_path / "a.txt").read_text() == "new\n"
    assert [(b["model"], b["reasoning_effort"]) for _, b in wire] == [
        ("gpt-6-luna", "none"), ("gpt-6.3-astra", "xhigh"), ("gpt-6-luna", "low"),
    ]
    for url, body in wire:
        assert url == "https://api.openai.com/v1/chat/completions"
        assert "temperature" not in body and "max_tokens" not in body
        assert body["max_completion_tokens"] > 0


def test_default_nanogpt_generation_and_apply_are_unchanged(monkeypatch, wire):
    monkeypatch.setattr(sys, "argv", ["patchling", "edit", "a.txt", "--apply", "--model-first", "--nobeep"])
    assert core.main() == 0
    assert len(wire) == 2
    for url, body in wire:
        assert url == "https://nano-gpt.com/api/v1/chat/completions"
        assert body["model"] == "tencent/hy4-flash"
        assert set(body) == {"messages", "model", "temperature", "max_tokens"}


def test_apply_command_accepts_effort(monkeypatch, wire):
    monkeypatch.setattr(sys, "argv", ["gptpatch", "--diff", PATCH, "--model-first", "--reasoning-effort", "low"])
    assert gptpatch.main() == 0
    assert wire[0][1]["reasoning_effort"] == "low"


@pytest.mark.parametrize("flags", [
    ["--reasoning-effort", " "], ["--apply-reasoning-effort", ""], ["--filter-reasoning-effort", "low"],
    ["--generation-timeout", "0"], ["--generation-timeout", "inf"], ["--generation-timeout", "nan"],
])
def test_invalid_options_stop_before_generation(monkeypatch, wire, flags):
    monkeypatch.setattr(sys, "argv", ["patchling", "edit", "--call", *flags])
    with pytest.raises(SystemExit) as error:
        core.main()
    assert error.value.code == 2
    assert not wire


def test_explicit_timeout_for_generation(monkeypatch, tmp_path, wire):
    def complete(**options):
        assert options["timeout"] == 1200.5
        return {"choices": [{"message": {"content": f"```diff\n{PATCH}```"}}]}

    monkeypatch.setattr(core, "call_llm", complete)
    monkeypatch.setattr(sys, "argv", [
        "patchling", "--openai", "--call", "--generation-timeout", "1200.5", "edit", "a.txt",
    ])
    assert core.main() == 0
    assert (tmp_path / "diff.patch").read_text().strip() == PATCH.strip()
    assert not wire


def test_openai_defaults_ignore_model_and_provider_overrides(monkeypatch, wire):
    for name in ("MODEL", "SMARTAPPLY_MODEL", "FILTER_MODEL"):
        monkeypatch.setenv("PATCHLING_" + name, "vendor/chat")
    monkeypatch.setattr(sys, "argv", ["gptdiff", "edit", "a.txt", "--openai", "--call", "--nobeep"])
    assert core.main() == 0
    monkeypatch.setattr(sys, "argv", ["patchling-apply", "diff.patch", "--openai", "--model-first", "--nobeep"])
    assert gptpatch.main() == 0
    assert len(wire) == 2
    for url, body in wire:
        assert url == "https://api.openai.com/v1/chat/completions"
        assert body["model"] == "gpt-6-luna" and "reasoning_effort" not in body


@pytest.mark.parametrize("flags", [["--call"], ["--filter-relevant"], ["--apply"]])
def test_openai_never_uses_another_key(monkeypatch, wire, flags, capsys):
    monkeypatch.delenv("OPENAI_API_KEY")
    monkeypatch.setattr(sys, "argv", ["patchling", "edit", "a.txt", "--openai", *flags])
    assert core.main() == 1
    assert "OPENAI_API_KEY" in capsys.readouterr().out
    assert not wire


def test_options_bind_only_the_requested_provider(monkeypatch, wire):
    import patchling

    monkeypatch.setenv("PATCHLING_LLM_BASE_URL", "https://proxy.test/v1")
    monkeypatch.setenv("PATCHLING_MODEL", "vendor/model")
    opts = patchling.openai_options(model="gpt-6.3-astra", reasoning_effort="xhigh")
    assert patchling.generate_diff("file", "edit", **opts) == PATCH
    assert wire[0][0] == "https://api.openai.com/v1/chat/completions"
    assert wire[0][1]["reasoning_effort"] == "xhigh"
    assert patchling.resolve_base_url() == "https://proxy.test/v1"
    assert patchling.openai_options()["model"] == "gpt-6-luna"
    with pytest.raises(ValueError, match="OPENAI_API_KEY"):
        patchling.openai_options(api_key="")
    monkeypatch.delenv("OPENAI_API_KEY")
    with pytest.raises(ValueError, match="OPENAI_API_KEY"):
        patchling.openai_options()
    assert patchling.openai_options(api_key=" explicit ")["api_key"] == "explicit"
    assert len(wire) == 1
