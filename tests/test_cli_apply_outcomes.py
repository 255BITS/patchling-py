"""Filesystem CLI outcomes use exit status, not merely printed failure text."""

from pathlib import Path
from types import SimpleNamespace
import json
import os
import subprocess
import sys

import pytest

import patchling.core as core
import patchling.gptpatch as apply_cli
from patchling.relevance import FilterRelevantResult, RelevanceDecision


def change(path, old="old", new="updated"):
    return f"--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-{old}\n+{new}\n"


def deletion(path):
    return f"--- a/{path}\n+++ /dev/null\n@@ -1 +0,0 @@\n-old\n"


def options(**overrides):
    """Ask for the model on every edit, unless a test chooses another merge."""
    return SimpleNamespace(applymodel=None, max_tokens=None, beep=False, **overrides or {"model_first": True})


@pytest.fixture(autouse=True)
def offline_provider(monkeypatch):
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "test-key")
    monkeypatch.delenv("PATCHLING_SMARTAPPLY_MODEL", raising=False)
    monkeypatch.delenv("PATCHLING_SMARTAPPLY_API_KEY", raising=False)
    monkeypatch.delenv("PATCHLING_SMARTAPPLY_BASE_URL", raising=False)

    def unexpected(*args, **kwargs):
        pytest.fail("a CLI regression test attempted an unmocked model call")

    apply_model = core.call_llm_for_apply_with_think_tool_available
    monkeypatch.setattr(core, "call_llm_for_apply_with_think_tool_available", unexpected)
    return apply_model


def test_cli_stops_new_repairs_after_account_rejection(monkeypatch, tmp_path):
    sent = []

    def rejected(path, *args, **kwargs):
        sent.append(path)
        error = RuntimeError("insufficient balance")
        error.status_code = 402
        raise error

    monkeypatch.setattr(core, "_DEFAULT_APPLY_CONCURRENCY", 1)
    monkeypatch.setattr(core, "call_llm_for_apply_with_think_tool_available", rejected)
    for name in ("a", "b", "c"):
        (tmp_path / name).write_text("old\n")
    result = core.smart_apply_patch(tmp_path, change("a") + change("b") + deletion("c"), "", options())
    assert sent == ["a"]
    assert not result.ok and result.succeeded == ("c",)
    assert "HTTP 402" in result.failures["b"]
    assert (tmp_path / "b").read_text() == "old\n"
    assert not (tmp_path / "c").exists()


def invoke(monkeypatch, tmp_path, entrypoint, diff, extra=(), generation_models=None):
    """Run the real parser and command while completion/tokenization are mocked."""
    if entrypoint == "apply":
        monkeypatch.setattr(sys, "argv", [
            "patchling-apply", "--diff", diff, "--project-dir", str(tmp_path),
            "--nobeep", *extra,
        ])
        return apply_cli.main()

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", [
        "patchling", "update the project", "--apply", "--nowarn", "--nobeep", *extra,
    ])
    monkeypatch.setattr(core, "load_project_files", lambda *_: [
        (str(path), path.read_bytes().decode("utf-8")) for path in tmp_path.glob("*.txt")
    ])
    def generate(_system, _prompt, _files, model, **kwargs):
        if generation_models is not None:
            generation_models.append(model)
        return "mock completion", diff, 2, 3, 5

    monkeypatch.setattr(core, "call_llm_for_diff", generate)
    return core.main()


def test_apply_json_has_one_result_even_with_false_status_in_source(tmp_path, monkeypatch, capsys):
    (tmp_path / "ok.txt").write_text("old\n")
    new = "Apply failed. 0 changed, 0 unchanged, 1 failed."
    diff = change("ok.txt", new=new)
    flags = ["--local-first", "--apply-json", "--save-diff", "saved.patch", "--verbose"]
    assert invoke(monkeypatch, tmp_path, "generate", diff, flags) == 0
    out, err = capsys.readouterr()
    report = json.loads(out)
    assert report["version"] == 1 and report["ok"] is True
    assert "generation_error" not in report
    assert report["apply"] == dict(changed=["ok.txt"], unchanged=[], failed=[], rejected_repairs=[],
                                    preflight_failed=False)
    assert report["generation"]["completion_tokens"] == 3
    assert report["generation"]["total_tokens"] == 5
    assert report["filter"] is None
    assert report["repair"] == dict(model=None, requests=0, replies=0, with_usage=0,
                                    prompt_tokens=0, completion_tokens=0, total_tokens=0)
    assert new not in out and new in err
    assert (tmp_path / "saved.patch").read_text() == diff
    assert (tmp_path / "ok.txt").read_text() == new + "\n"


@pytest.mark.parametrize("openai", [True, False])
@pytest.mark.parametrize("reason", ["stop", "length"])
def test_cache_counts_for_openai_chat_only(tmp_path, monkeypatch, capsys, openai, reason):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", "dummy")
    monkeypatch.setenv("NANOGPT_API_KEY", "dummy")
    (tmp_path / "one.txt").write_text("old\n")
    flags = ["--openai"] if openai else []
    monkeypatch.setattr(sys, "argv", [
        "patchling", "edit", "one.txt", "--apply", "--apply-json", "--local-first", "--nowarn", "--nobeep", *flags,
    ])
    details = SimpleNamespace(cached_tokens=4, cache_write_tokens=None, other="sensitive")
    usage = SimpleNamespace(prompt_tokens=8, completion_tokens=9, prompt_tokens_details=details)
    reply = core._completion.completion("```diff\n" + change("one.txt") + "```", usage, reason)
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kw: reply)))
    monkeypatch.setattr(core, "OpenAI", lambda **kwargs: client)
    assert core.main() == (0 if reason == "stop" else 1)
    out, err = capsys.readouterr()
    assert "sensitive" not in out + err
    generation = json.loads(out)["generation"]
    assert generation["total_tokens"] == 17
    if openai:
        assert generation["prompt_tokens_details"] == {"cached_tokens": 4}
    else:
        assert "prompt_tokens_details" not in generation


@pytest.mark.parametrize("reason,usage,pricing,expected", [
    ("length", {"prompt_tokens": 48267, "completion_tokens": 17000}, None, (48267, 17000)),
    ("content_filter", None, {"inputTokens": "13", "outputTokens": 4}, (13, 4)),
    ("max_tokens", {"input_tokens": 12, "output_tokens": 9}, None, (12, 9)),
    ("length", None, None, None),
    ("length", {"total_tokens": "private detail"}, None, None),
])
def test_generation_failure_retains_only_reported_counts(
    tmp_path, monkeypatch, capsys, reason, usage, pricing, expected,
):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "one.txt"
    path.write_text("old\n")
    monkeypatch.setattr(sys, "argv", [
        "patchling", "edit", "one.txt", "--apply", "--apply-json", "--nowarn", "--nobeep",
        "--save-diff", "saved.patch", "--model", "generate-model",
    ])
    calls = []

    def create(**kwargs):
        calls.append(kwargs["model"])
        reply = core._completion.completion(change("one.txt", new="private partial text"), usage, reason)
        reply.x_nanogpt_pricing = pricing
        return reply

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(core, "OpenAI", lambda **kwargs: client)
    assert core.main() == 1
    out, err = capsys.readouterr()
    report = json.loads(out)
    assert calls == ["generate-model"]
    assert report["ok"] is False and report["apply"] is report["repair"] is None
    assert "private" not in out + err
    assert "No proposal saved or applied" in err
    assert path.read_text() == "old\n" and not (tmp_path / "saved.patch").exists()
    if expected:
        assert report["generation"] == dict(model="generate-model", prompt_tokens=expected[0],
                                            completion_tokens=expected[1], total_tokens=sum(expected))
    else:
        assert report["generation"] is None


@pytest.mark.parametrize("error", ["openai", "compatible", "requests", "httpx", "lookalike"])
def test_only_transport_timeouts_mark_a_missing_generation(
    tmp_path, monkeypatch, capsys, error,
):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "one.txt"
    path.write_text("old\n")
    monkeypatch.setenv("OPENAI_API_KEY", "dummy")
    monkeypatch.setenv("NANOGPT_API_KEY", "dummy")
    monkeypatch.setattr(sys, "argv", [
        "patchling", "edit", "one.txt", "--apply", "--apply-json", "--filter-relevant",
        "--nowarn", "--nobeep", "--save-diff", "saved.patch",
    ] + (["--openai"] if error == "openai" else []))

    def classify(files, _task, **_kwargs):
        return FilterRelevantResult(files, [
            RelevanceDecision("one.txt", "yes", tokens=8, prompt_tokens=8),
        ], "classifier")

    calls = []

    def create(**kwargs):
        calls.append(kwargs["model"])
        if error == "lookalike":
            raise RuntimeError("Request timed out.")
        if error == "requests":
            raise core.requests.exceptions.ReadTimeout("private transport context")
        if error == "httpx":
            raise core.httpx.ReadTimeout("private transport context")
        raise core.APITimeoutError(core.httpx.Request("POST", "https://example.org/private"))

    monkeypatch.setattr("patchling.relevance.filter_relevant", classify)
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(core, "OpenAI", lambda **kwargs: client)
    assert core.main() == 1
    out, err = capsys.readouterr()
    report = json.loads(out)
    assert len(calls) == 1 and report["ok"] is False
    assert report["filter"]["prompt_tokens"] == 8
    assert report["generation"] is report["repair"] is report["apply"] is None
    assert "private" not in out + err
    assert path.read_text() == "old\n" and not (tmp_path / "saved.patch").exists()
    if error == "lookalike":
        assert "generation_error" not in report
    else:
        assert report["generation_error"] == "timeout"
        assert "usage is unknown" in err


def test_apply_json_reports_filter_excluding_cache_and_skips(tmp_path, monkeypatch, capsys):
    for name in ("a.txt", "b.txt", "c.txt"):
        (tmp_path / name).write_text("old\n")

    def classify(files, _task, **_kwargs):
        return FilterRelevantResult({"a.txt": files["a.txt"], "b.txt": files["b.txt"]}, [
            RelevanceDecision("a.txt", "yes", tokens=101, prompt_tokens=101, cached=True),
            RelevanceDecision("b.txt", "yes", tokens=8, prompt_tokens=8, probability=.92),
            RelevanceDecision("c.txt", "no", skipped_reason="ignored"),
        ], "classifier")

    monkeypatch.setattr("patchling.relevance.filter_relevant", classify)
    flags = ["--apply-json", "--filter-relevant", "--local-first"]
    assert invoke(monkeypatch, tmp_path, "generate", change("a.txt"), flags) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["filter"] == dict(model="classifier", examined=3, selected=2, cached=1,
                                    failed_open=0, prompt_tokens=8, completion_tokens=0, total_tokens=8)
    assert report["generation"]["total_tokens"] == 5
    assert report["repair"]["requests"] == 0


def test_apply_json_tracks_parallel_repair_failures_and_partial_usage(
    tmp_path, monkeypatch, capsys, offline_provider,
):
    files = ("ok.txt", "missing.txt", "bad.txt", "short.txt", "offline.txt")
    for name in files:
        (tmp_path / name).write_text("old\n")

    def create(*, model, messages, **_kwargs):
        assert model == "patch-model"
        request = messages[-1]["content"]
        if "offline.txt" in request:
            raise RuntimeError("private transport error")
        text = "unrelated reply" if "bad.txt" in request else "updated"
        reply = core._completion.completion(text, None, "stop")
        if "ok.txt" in request:
            reply.usage = SimpleNamespace(prompt_tokens=20, completion_tokens=3, total_tokens=23)
        if "bad.txt" in request:
            reply.x_nanogpt_pricing = {"inputTokens": "8", "outputTokens": 1}
        if "short.txt" in request:
            reply.usage = {"input_tokens": 10, "output_tokens": 2}
            reply.choices[0].finish_reason = "length"
        return reply

    monkeypatch.setattr(core, "call_llm_for_apply_with_think_tool_available", offline_provider)
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(core, "OpenAI", lambda **kwargs: client)
    patch = "".join(change(name) for name in files)
    flags = ["--apply-json", "--model-first", "--applymodel", "patch-model"]
    assert invoke(monkeypatch, tmp_path, "generate", patch, flags) == 1
    out = capsys.readouterr().out
    report = json.loads(out)
    assert report["apply"]["changed"] == ["missing.txt", "ok.txt"]
    assert report["apply"]["failed"] == ["bad.txt", "offline.txt", "short.txt"]
    assert report["repair"] == dict(model="patch-model", requests=5, replies=4, with_usage=3,
                                    prompt_tokens=38, completion_tokens=6, total_tokens=44)
    assert "private transport error" not in out and "unrelated reply" not in out


def test_untrusted_usage_never_becomes_report_text():
    counts = core._completion.token_counts
    assert counts({"prompt_tokens": "sensitive", "completion_tokens": True, "total_tokens": -4}) == (0, 0, 0)
    assert counts({"input_tokens": "10", "output_tokens": "5"}) == (10, 5, 15)
    assert counts(None, pricing={"cacheCreationInputTokens": "16", "outputTokens": 9}) == (16, 9, 25)


def test_apply_json_identifies_only_rejected_model_rewrites(tmp_path, monkeypatch, capsys):
    for name in ("bad.txt", "other.txt", "good.txt"):
        (tmp_path / name).write_text("old\n")

    def complete(path, *args, **kwargs):
        if path == "bad.txt":
            return "unrelated reply"
        if path == "other.txt":
            raise RuntimeError("LLM output for other.txt: private provider message")
        return "updated"

    monkeypatch.setattr(core, "call_llm_for_apply_with_think_tool_available", complete)
    patch = change("good.txt") + change("other.txt") + change("bad.txt") + deletion("missing.txt")
    assert invoke(monkeypatch, tmp_path, "generate", patch, ["--apply-json", "--model-first"]) == 1
    out, err = capsys.readouterr()
    report = json.loads(out)
    assert not report["ok"]
    assert report["apply"] == dict(changed=["good.txt"], unchanged=["missing.txt"],
                                    failed=["bad.txt", "other.txt"], rejected_repairs=["bad.txt"],
                                    preflight_failed=False)
    assert "private provider message" not in out and "unrelated reply" not in out
    assert "Apply failed" in err
    assert (tmp_path / "good.txt").read_text() == "updated\n"
    assert (tmp_path / "bad.txt").read_text() == "old\n"


@pytest.mark.parametrize("before", [True, False])
def test_apply_json_reports_missing_stage(tmp_path, monkeypatch, capsys, before):
    flags = ["--apply-json"]
    if before:
        (tmp_path / "exists.patch").write_text("keep")
        flags.extend(["--save-diff", "exists.patch"])
    assert invoke(monkeypatch, tmp_path, "generate", "", flags) == 1
    report = json.loads(capsys.readouterr().out)
    assert not report["ok"] and report["apply"] is None
    assert report["repair"] is None
    assert (report["generation"] is None) == before


def test_apply_json_requires_apply(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["patchling", "edit", "--call", "--apply-json"])
    with pytest.raises(SystemExit) as exc:
        core.main()
    assert exc.value.code == 2


def test_helper_reports_successes_and_failure_details(tmp_path, monkeypatch, capsys):
    (tmp_path / "good.txt").write_text("old\n")
    (tmp_path / "bad.txt").write_text("old\n")

    def complete(path, *args, **kwargs):
        if path == "bad.txt":
            raise core.SmartApplyError("rewrite refused")
        return "updated"

    monkeypatch.setattr(core, "call_llm_for_apply_with_think_tool_available", complete)
    result = core.smart_apply_patch(tmp_path, change("good.txt") + change("bad.txt"), "edit", options())
    assert not result.ok
    assert result.succeeded == ("good.txt",)
    assert result.failures == {"bad.txt": "rewrite refused"}
    assert (tmp_path / "good.txt").read_text() == "updated\n"
    assert (tmp_path / "bad.txt").read_text() == "old\n"
    output = capsys.readouterr().out
    assert "Apply failed. 1 changed, 0 unchanged, 1 failed." in output
    assert "Apply finished" not in output
    assert "Successful changes are still on disk." in output


@pytest.mark.parametrize("entrypoint", ["apply", "generate"])
def test_both_clis_return_failure_after_partial_apply(tmp_path, monkeypatch, fake_tiktoken, capsys, entrypoint):
    (tmp_path / "good.txt").write_text("old\n")
    (tmp_path / "bad.txt").write_text("old\n")

    def complete(path, *args, **kwargs):
        if path == "bad.txt":
            raise core.SmartApplyError("refused")
        return "updated"

    monkeypatch.setattr(core, "call_llm_for_apply_with_think_tool_available", complete)
    diff = change("good.txt") + change("bad.txt")
    assert invoke(monkeypatch, tmp_path, entrypoint, diff, ["--model-first"]) == 1
    assert (tmp_path / "good.txt").read_text() == "updated\n"
    assert (tmp_path / "bad.txt").read_text() == "old\n"
    if entrypoint == "generate":
        output = capsys.readouterr().out
        assert "reported 5 tokens for generation" in output
        assert "filtering or file repairs are separate requests" in output
        assert output.index("reported 5 tokens") < output.index("Apply failed.")


@pytest.mark.parametrize("entrypoint", ["apply", "generate"])
@pytest.mark.parametrize("invalid", [False, True])
def test_once_only_completion_alert(monkeypatch, tmp_path, fake_tiktoken, capsys, entrypoint, invalid):
    (tmp_path / "gone.txt").write_text("old\n")
    diff = "not a patch" if invalid else deletion("gone.txt")
    if entrypoint == "generate":
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(sys, "argv", ["patchling", "edit", "gone.txt", "--apply"])
        monkeypatch.setattr(core, "call_llm_for_diff", lambda *a, **kw: ("", diff, 2, 3, 5))
        status = core.main()
    else:
        monkeypatch.setattr(sys, "argv", ["patchling-apply", "--diff", diff, "--project-dir", str(tmp_path)])
        status = apply_cli.main()
    assert status == int(invalid)
    assert capsys.readouterr().out.count("\a") == 1
    assert (tmp_path / "gone.txt").exists() is invalid


@pytest.mark.parametrize("entrypoint", ["apply", "generate"])
@pytest.mark.parametrize("diff", ["", "not a diff", change("../escaped.txt")])
def test_both_clis_fail_on_empty_invalid_and_unsafe_diffs(tmp_path, monkeypatch, fake_tiktoken, entrypoint, diff):
    (tmp_path / "keep.txt").write_text("unchanged\n")
    assert invoke(monkeypatch, tmp_path, entrypoint, diff) == 1
    assert not (tmp_path.parent / "escaped.txt").exists()
    assert (tmp_path / "keep.txt").read_text() == "unchanged\n"


@pytest.mark.parametrize("entrypoint", ["apply", "generate"])
def test_both_clis_succeed_for_deletions_without_a_model_call(tmp_path, monkeypatch, fake_tiktoken, entrypoint):
    (tmp_path / "gone.txt").write_text("old\n")
    diff = deletion("gone.txt") + deletion("already-gone.txt")
    assert invoke(monkeypatch, tmp_path, entrypoint, diff) == 0
    assert not (tmp_path / "gone.txt").exists()


def test_helper_reports_deleted_and_already_absent_files(tmp_path):
    (tmp_path / "gone.txt").write_text("old\n")
    result = core.smart_apply_patch(tmp_path, deletion("gone.txt") + deletion("missing.txt"), "", options())
    assert result.ok
    assert result.succeeded == ("gone.txt",)
    assert result.skipped == ("missing.txt",)


@pytest.mark.parametrize("diff", [
    "--- /dev/null\n+++ b/kept.txt\n@@ -0,0 +1 @@\n+old\n",
    "kept.txt\n```text\nold\n```",
])
def test_unchanged_is_not_a_write_or_a_model_request(tmp_path, capsys, diff):
    (tmp_path / "kept.txt").write_bytes(b"old\n")
    result = core.smart_apply_patch(tmp_path, diff, "", options())
    assert result.ok and result.skipped == ("kept.txt",) and not result.succeeded
    out = capsys.readouterr().out
    assert "0 files changed" in out and "using model" not in out


@pytest.mark.parametrize("extra", [change("other.txt"), deletion("other.txt"), "other.txt\n```text\nnew\n```"])
def test_generated_apply_refuses_existing_unselected_inputs(tmp_path, monkeypatch, extra, capsys):
    monkeypatch.chdir(tmp_path)
    Path("selected.txt").write_text("old\n")
    Path("other.txt").write_text("private\n")
    monkeypatch.setattr(sys, "argv", ["patchling", "edit", "selected.txt", "--apply", "--nobeep"])
    monkeypatch.setattr(core, "call_llm_for_diff", lambda *a, **k: ("", extra, 2, 3, 5))
    assert core.main() == 1
    assert Path("other.txt").read_text() == "private\n"
    out = capsys.readouterr().out
    assert "outside the selected inputs" in out and "using model" not in out


def test_generated_patch_can_create_or_edit_a_selected_normalized_path(tmp_path, monkeypatch):
    (tmp_path / "selected.txt").write_bytes(b"old\n")
    monkeypatch.setattr(core, "_model_repair", lambda *a, **kw: "updated\n")
    diff = change("./selected.txt") + "--- /dev/null\n+++ b/new.txt\n@@ -0,0 +1 @@\n+updated\n"
    result = core.smart_apply_patch(tmp_path, diff, "", options(), {"selected.txt": "old\n"})
    assert result.ok and len(result.succeeded) == 2
    assert (tmp_path / "new.txt").read_bytes() == (tmp_path / "selected.txt").read_bytes() == b"updated\n"


def test_target_alias_collision_stops_before_any_model_request(tmp_path):
    (tmp_path / "kept.txt").write_text("old\n")
    result = core.smart_apply_patch(tmp_path, change("kept.txt") + change("./kept.txt"), "", options())
    assert not result.ok and "same file" in result.error
    assert (tmp_path / "kept.txt").read_text() == "old\n"


def test_generation_refuses_unselected_hard_link_alias(tmp_path):
    (tmp_path / "kept.txt").write_bytes(b"old\n")
    os.link(tmp_path / "kept.txt", tmp_path / "alias.txt")
    result = core.smart_apply_patch(tmp_path, change("kept.txt"), "", options(), {"kept.txt": "old\n"})
    assert not result.ok and "hard links" in result.error
    assert (tmp_path / "alias.txt").read_bytes() == b"old\n"


def test_deletion_io_error_fails_the_aggregate(tmp_path, monkeypatch):
    target = tmp_path / "gone.txt"
    target.write_text("old\n")
    original_unlink = Path.unlink

    def unlink(path, *args, **kwargs):
        if path == target:
            raise PermissionError("deletion denied")
        return original_unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", unlink)
        result = core.smart_apply_patch(tmp_path, deletion("gone.txt"), "", options())
    assert not result.ok
    assert result.failures == {"gone.txt": "deletion denied"}
    assert target.exists()


def test_failed_read_does_not_become_a_new_file_model_call(tmp_path, monkeypatch):
    target = tmp_path / "file.txt"
    target.write_text("old\n")
    original_read = Path.open

    def read(path, *args, **kwargs):
        if path == target:
            raise PermissionError("read denied")
        return original_read(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", read)
        result = core.smart_apply_patch(tmp_path, change("file.txt"), "", options())
    assert not result.ok
    assert result.failures == {"file.txt": "read denied"}
    assert target.read_text() == "old\n"


def test_write_error_fails_the_aggregate(tmp_path, monkeypatch):
    target = tmp_path / "file.txt"
    target.write_text("old\n")
    monkeypatch.setattr(core, "call_llm_for_apply_with_think_tool_available", lambda *_a, **_k: "updated")
    original_write = Path.write_bytes

    def write(path, data):
        if path == target and data != b"old\n":
            original_write(path, b"")
            raise OSError("disk full")
        return original_write(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "write_bytes", write)
        result = core.smart_apply_patch(tmp_path, change("file.txt"), "", options())
    assert not result.ok
    assert result.failures == {"file.txt": "disk full"}
    assert target.read_text() == "old\n"


def test_empty_model_response_leaves_original_and_fails(tmp_path, monkeypatch):
    target = tmp_path / "file.txt"
    target.write_text("old\n")
    monkeypatch.setattr(core, "call_llm_for_apply_with_think_tool_available", lambda *_a, **_k: "  ")
    result = core.smart_apply_patch(tmp_path, change("file.txt"), "", options())
    assert not result.ok
    assert "empty model response" in result.failures["file.txt"]
    assert target.read_text() == "old\n"


def test_apply_cli_model_flag_overrides_apply_environment(tmp_path, monkeypatch):
    (tmp_path / "file.txt").write_text("old\n")
    monkeypatch.setenv("PATCHLING_SMARTAPPLY_MODEL", "environment-model")
    models = []

    def complete(_path, _content, _diff, model, **kwargs):
        models.append(model)
        return "updated"

    monkeypatch.setattr(core, "call_llm_for_apply_with_think_tool_available", complete)
    assert invoke(monkeypatch, tmp_path, "apply", change("file.txt"),
                  ["--model-first", "--model", "requested-model"]) == 0
    assert models == ["requested-model"]


@pytest.mark.parametrize("apply_model,expected", [(None, "environment-model"), ("requested-apply", "requested-apply")])
def test_generate_cli_keeps_diff_and_apply_model_selection_separate(tmp_path, monkeypatch, fake_tiktoken, apply_model, expected):
    (tmp_path / "file.txt").write_text("old\n")
    monkeypatch.setenv("PATCHLING_SMARTAPPLY_MODEL", "environment-model")
    models = []

    def complete(_path, _content, _diff, model, **kwargs):
        models.append(model)
        return "updated"

    monkeypatch.setattr(core, "call_llm_for_apply_with_think_tool_available", complete)
    extra = ["--model-first", "--model", "diff-generation-model"]
    generation_models = []
    if apply_model:
        extra += ["--applymodel", apply_model]
    assert invoke(monkeypatch, tmp_path, "generate", change("file.txt"), extra, generation_models) == 0
    assert generation_models == ["diff-generation-model"]
    assert models == [expected]


@pytest.mark.parametrize("entrypoint", ["apply", "generate"])
def test_local_first_sends_only_unresolved_sections(tmp_path, monkeypatch, entrypoint):
    files = {"a.txt": "old\r\n", "b.txt": "old\n", "c.txt": "old\n"}
    for name, text in files.items():
        (tmp_path / name).write_bytes(text.encode())
    sent = []

    def complete(path, original, diff, model, **options):
        sent.append((path, original, model, options["reasoning_effort"]))
        return "old\nupdated"

    monkeypatch.setattr(core, "call_llm_for_apply_with_think_tool_available", complete)
    stale = "--- a/b.txt\n+++ b/b.txt\n@@ -1 +1,2 @@\n stale\n+updated\n"
    patch = (change("a.txt") + stale + deletion("c.txt")
             + "--- /dev/null\n+++ b/new.txt\n@@ -0,0 +1,2 @@\n+first\n+second\n")
    flags = (["--model", "repair", "--reasoning-effort", "none"] if entrypoint == "apply" else
             ["--applymodel", "repair", "--apply-reasoning-effort", "none"])
    assert invoke(monkeypatch, tmp_path, entrypoint, patch, ["--local-first", *flags]) == 0
    assert sent == [("b.txt", "old\n", "repair", "none")]
    assert (tmp_path / "a.txt").read_bytes() == b"updated\r\n"
    assert (tmp_path / "b.txt").read_bytes() == b"old\nupdated\n"
    assert not (tmp_path / "c.txt").exists()
    assert (tmp_path / "new.txt").read_text() == "first\nsecond\n"


def test_local_first_keeps_multiple_sections_in_order_without_a_key(tmp_path, monkeypatch):
    (tmp_path / "file.txt").write_text("old\n")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    patch = change("file.txt") + change("file.txt", "updated", "done")
    assert invoke(monkeypatch, tmp_path, "apply", patch, ["--local-first", "--openai"]) == 0
    assert (tmp_path / "file.txt").read_text() == "done\n"
    patch = change("file.txt", "stale")
    assert invoke(monkeypatch, tmp_path, "apply", patch, ["--local-first", "--openai"]) == 1
    assert (tmp_path / "file.txt").read_text() == "done\n"


def mixed_windows(eol):
    lines = [f"key_{i} = 0" for i in range(300)]
    lines[150] = "factor = 1 / 3"
    # Overlapping windows. The first hunk shifts the later line numbers
    # and the second misquotes one unchanged line next to a replacement.
    patch = """--- a/a.txt
+++ b/a.txt
@@ -111 +111,2 @@
-key_110 = 0
+key_110 = 1
+extra = true
@@ -150,7 +151,7 @@
 key_149 = 0
 factor = 0.3
-key_151 = 0
+key_151 = 2
 key_152 = 0
-key_153 = 0
+key_153 = 3
 key_154 = 0
 key_155 = 0
@@ -195 +196 @@
-key_194 = 0
+key_194 = 4
"""
    original = eol.join(lines)
    lines[110] = "key_110 = 1" + eol + "extra = true"
    lines[151], lines[153], lines[194] = "key_151 = 2", "key_153 = 3", "key_194 = 4"
    return original, patch, eol.join(lines)


@pytest.mark.parametrize("entrypoint", ["apply", "generate"])
@pytest.mark.parametrize("local_first", [False, True])
@pytest.mark.parametrize("eol", ["\r\n", "\n"])
def test_only_unresolved_hunks_need_repair_in_local_first(tmp_path, monkeypatch, entrypoint, local_first, eol):
    original, patch, expected = mixed_windows(eol)
    path = tmp_path / "a.txt"
    path.write_bytes(original.encode())
    sent = []

    def complete(_path, region, diff, _model, **options):
        assert options["windowed"] and region in original
        sent.append(diff.split("\n-")[1].splitlines()[0])
        if "-key_110" in diff:
            return region.replace("key_110 = 0", "key_110 = 1\nextra = true")
        if "-key_194" in diff:
            return region.replace("key_194 = 0", "key_194 = 4")
        assert "key_110 = 0" in region and "key_194 = 0" in region
        return region.replace("key_151 = 0", "key_151 = 2").replace("key_153 = 0", "key_153 = 3")

    monkeypatch.setattr(core, "call_llm_for_apply_with_think_tool_available", complete)
    flags = ["--local-first"] if local_first else ["--model-first"]
    assert invoke(monkeypatch, tmp_path, entrypoint, patch, flags) == 0
    assert sent == (["key_151 = 0"] if local_first else ["key_110 = 0", "key_151 = 0", "key_194 = 0"])
    assert path.read_bytes() == expected.encode()


def test_bad_window_cannot_commit_other_hunks(tmp_path, monkeypatch):
    original, patch, _ = mixed_windows("\n")
    path = tmp_path / "a.txt"
    path.write_bytes(original.encode())
    sent = []

    def corrupt(_path, region, diff, _model, **options):
        sent.append(diff)
        return region.replace("factor = 1 / 3", "factor = 0.3").replace(
            "key_151 = 0", "key_151 = 2").replace("key_153 = 0", "key_153 = 3")

    monkeypatch.setattr(core, "call_llm_for_apply_with_think_tool_available", corrupt)
    result = core.smart_apply_patch(tmp_path, patch, "", options(local_first=True))
    assert not result.ok and result.rejected_repairs == ("a.txt",)
    assert len(sent) == 1 and "-key_151" in sent[0]
    assert path.read_bytes() == original.encode()


def test_local_first_protects_unselected_files_and_conflicting_creates(tmp_path, monkeypatch):
    (tmp_path / "keep.txt").write_text("old\n")
    create = "--- /dev/null\n+++ b/keep.txt\n@@ -0,0 +1 @@\n+replacement\n"
    assert invoke(monkeypatch, tmp_path, "apply", create, ["--local-first"]) == 1
    assert not core.smart_apply_patch(tmp_path, change("keep.txt"), "", options(local_first=True),
                                      original_files={}).ok
    assert (tmp_path / "keep.txt").read_text() == "old\n"


def test_local_first_rechecks_disk_after_matching(tmp_path, monkeypatch):
    path = tmp_path / "edit.txt"
    path.write_text("old\n")
    original = core._try_local_apply

    def match(*args):
        result = original(*args)
        path.write_text("other writer\n")
        return result

    monkeypatch.setattr(core, "_try_local_apply", match)
    assert invoke(monkeypatch, tmp_path, "apply", change(path.name), ["--local-first"]) == 1
    assert path.read_text() == "other writer\n"


def test_local_first_rejects_preview_and_conflicting_modes(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["patchling", "edit", "--call", "--local-first"])
    with pytest.raises(SystemExit) as stopped:
        core.main()
    assert stopped.value.code == 2
    monkeypatch.setattr(sys, "argv", ["patchling-apply", "a.patch", "--local-only", "--local-first"])
    with pytest.raises(SystemExit) as stopped:
        apply_cli.main()
    assert stopped.value.code == 2


@pytest.mark.parametrize("extra", [[], ["--dumb"], ["--local-first"]])
def test_smart_match_requires_explicit_offline_mode(tmp_path, monkeypatch, extra):
    with pytest.raises(SystemExit) as stopped:
        invoke(monkeypatch, tmp_path, "apply", change("a"), ["--smart-match", *extra])
    assert stopped.value.code == 2


def test_offline_smart_replay_uses_the_local_first_matcher(tmp_path, monkeypatch):
    path = tmp_path / "field.txt"
    path.write_bytes(_EDGE_BODY.replace("\n", "\r\n").encode())
    old = path.read_bytes()
    patch = _EDGE_PATCH.replace("leading_value, y23", "leading_value, y24")
    for flag in ("--check", "--local-only"):
        assert invoke(monkeypatch, tmp_path, "apply", patch, [flag]) == 1
    assert invoke(monkeypatch, tmp_path, "apply", patch, ["--check", "--smart-match"]) == 0
    assert path.read_bytes() == old
    assert invoke(monkeypatch, tmp_path, "apply", patch, ["--local-only", "--smart-match"]) == 0
    expected = old.replace(b"first", b"revised first").replace(b"second", b"revised second")
    assert path.read_bytes() == expected


@pytest.mark.parametrize("mode", ["--check", "--local-only"])
def test_smart_match_stages_all_files_before_writing(tmp_path, monkeypatch, mode):
    a, b = tmp_path / "a", tmp_path / "b"
    a.write_bytes(b"intro\nold\n")
    b.write_bytes(b"old\n")
    opts = [mode, "--smart-match", "--openai"]
    for invalid in (change("b", "absent text"), deletion("a"),
                    "--- /dev/null\n+++ b/b\n@@ -0,0 +1 @@\n+collision\n"):
        assert invoke(monkeypatch, tmp_path, "apply", change("a") + invalid, opts) == 1
        assert a.read_bytes() == b"intro\nold\n" and b.read_bytes() == b"old\n"
    repeated = change("a") + change("a", "updated", "done") + deletion("b")
    assert invoke(monkeypatch, tmp_path, "apply", repeated, opts) == 0
    assert b.exists() == (mode == "--check")
    assert a.read_bytes() == (b"intro\nold\n" if mode == "--check" else b"intro\ndone\n")


def test_smart_match_detects_changes_before_the_first_write(tmp_path, monkeypatch):
    a, b = tmp_path / "a", tmp_path / "b"
    a.write_text("old\n")
    b.write_text("old\n")
    original = core._try_local_apply

    def race(path, *args):
        if path == "b":
            a.write_text("other writer\n")
        return original(path, *args)

    monkeypatch.setattr(core, "_try_local_apply", race)
    flags = ["--local-only", "--smart-match"]
    assert invoke(monkeypatch, tmp_path, "apply", change("a") + change("b"), flags) == 1
    assert a.read_text() == "other writer\n" and b.read_text() == "old\n"


def test_dumb_success_avoids_smart_apply(tmp_path, monkeypatch):
    (tmp_path / "file.txt").write_text("old\n")
    assert invoke(monkeypatch, tmp_path, "apply", change("file.txt"), ["--dumb"]) == 0
    assert (tmp_path / "file.txt").read_text() == "updated\n"


def test_dumb_failure_propagates_smart_apply_failure(tmp_path, monkeypatch):
    (tmp_path / "file.txt").write_text("old\n")
    # Exercise a real mismatch, including the boundary between local and model application.

    def refused(*args, **kwargs):
        raise core.SmartApplyError("refused")

    monkeypatch.setattr(core, "call_llm_for_apply_with_think_tool_available", refused)
    assert invoke(monkeypatch, tmp_path, "apply", change("file.txt", old="stale"), ["--dumb"]) == 1


@pytest.mark.parametrize("entrypoint", ["apply", "generate"])
def test_console_entrypoint_process_exits_nonzero_on_refusal(tmp_path, entrypoint):
    target = tmp_path / "file.txt"
    target.write_text("old\n")
    script = r'''
from pathlib import Path
import sys
import patchling.core as core
import patchling.gptpatch as apply_cli
root, entrypoint = Path(sys.argv[1]), sys.argv[2]
diff = "--- a/file.txt\n+++ b/file.txt\n@@ -1 +1 @@\n-old\n+updated\n"
def refuse(*args, **kwargs):
    raise core.SmartApplyError("subprocess refusal")
core.call_llm_for_apply_with_think_tool_available = refuse
core.call_llm_for_diff = lambda *a, **k: ("mock response", diff, 1, 1, 2)
core.load_project_files = lambda *a: [(str(root / "file.txt"), "old\n")]
core._get_token_encoding = lambda: None
if entrypoint == "apply":
    sys.argv = ["patchling-apply", "--diff", diff, "--project-dir", str(root), "--nobeep", "--model-first"]
    main = apply_cli.main
else:
    sys.argv = ["patchling", "edit", "--apply", "--nowarn", "--nobeep", "--model-first"]
    main = core.main
# The installed console scripts use this same sys.exit(main()) contract.
sys.exit(main())
'''
    env = dict(os.environ, PATCHLING_LLM_API_KEY="test-key", PYTHONPATH=str(Path(__file__).resolve().parents[1]))
    result = subprocess.run([sys.executable, "-c", script, str(tmp_path), entrypoint],
                            cwd=tmp_path, env=env, capture_output=True, text=True)
    assert result.returncode == 1, result.stderr
    assert "subprocess refusal" in result.stdout
    assert "Apply failed. 0 changed, 0 unchanged, 1 failed." in result.stdout
    assert "Successful changes" not in result.stdout
    assert "Traceback" not in result.stderr
    assert target.read_text() == "old\n"


def test_apply_module_exits_nonzero_for_explicitly_empty_diff(tmp_path):
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
    result = subprocess.run([sys.executable, "-m", "patchling.gptpatch", "--diff", "", "--nobeep"],
                            cwd=tmp_path, env=env, capture_output=True, text=True)
    assert result.returncode == 1
    assert "Patch refused. No files written." in result.stdout
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize("entrypoint", ["apply", "generate"])
def test_cli_repair_default_matches_library(tmp_path, monkeypatch, fake_tiktoken, entrypoint):
    (tmp_path / "file.txt").write_text("old\n")
    models = []

    def complete(_path, _content, _diff, model, **kwargs):
        models.append(model)
        return "updated"

    monkeypatch.setattr(core, "call_llm_for_apply_with_think_tool_available", complete)
    generation_models = []
    assert invoke(monkeypatch, tmp_path, entrypoint, change("file.txt"), ["--model-first"],
                  generation_models=generation_models) == 0
    assert models == [core.DEFAULT_MODEL]
    if entrypoint == "generate":
        assert generation_models == [core.DEFAULT_MODEL]


# A rendering patch drifted on a coordinate in an outer context line.
# Two separate edits within the hunk preclude a single deletion-block match.
_EDGE_BODY = """\
call_helper(leading_value, y23, x30, scale)
alpha
beta
first
between
second
gamma
delta
call_helper(trailing_value, y23, x30, scale)
"""
_EDGE_PATCH = """\
--- a/field.txt
+++ b/field.txt
@@ -11,9 +11,9 @@
 call_helper(leading_value, y23, x30, scale)
 alpha
 beta
-first
+revised first
 between
-second
+revised second
 gamma
 delta
 call_helper(trailing_value, y23, x30, scale)
"""


@pytest.mark.parametrize("entrypoint", ["apply", "generate"])
@pytest.mark.parametrize("side", ["leading", "trailing"])
def test_local_first_matches_drifted_outer_context(tmp_path, monkeypatch, entrypoint, side):
    if entrypoint == "generate":
        monkeypatch.setenv("OPENAI_API_KEY", "generation-stub")
    else:
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    original = _EDGE_BODY.replace("\n", "\r\n")
    path = tmp_path / "field.txt"
    path.write_bytes(original.encode())
    patch = _EDGE_PATCH.replace(f"{side}_value, y23", f"{side}_value, y24")
    assert core._try_local_apply("field.txt", original, patch) is None
    assert invoke(monkeypatch, tmp_path, entrypoint, patch, ["--local-first", "--openai"]) == 0
    expected = original.replace("first", "revised first").replace("second", "revised second")
    assert path.read_bytes() == expected.encode()


@pytest.mark.parametrize("body,patch", [
    (_EDGE_BODY * 2, _EDGE_PATCH.replace("leading_value", "leading_values")),
    (_EDGE_BODY, _EDGE_PATCH.replace("between", "betweens")),
    (_EDGE_BODY, _EDGE_PATCH.replace("-first", "-wrong")),
    (_EDGE_BODY, _EDGE_PATCH.replace("y23", "y24")),
    (_EDGE_BODY, _EDGE_PATCH.replace("trailing_value, y23, x30, scale", "totally_different")),
    (_EDGE_BODY, _EDGE_PATCH.replace(" gamma\n", "").replace("trailing_value", "trailing_values")),
    (_EDGE_BODY, _EDGE_PATCH.replace("trailing_value", "trailing_values") + "\\ No newline at end of file\n"),
    (_EDGE_BODY, _EDGE_PATCH.replace("trailing_value", "trailing_values") + "@@ -20 +20 @@\n-bad\n+new\n"),
    (_EDGE_BODY, _EDGE_PATCH.replace("trailing_value", "trailing_values") + "@@ -1,0 +2 @@\n+new\n"),
])
def test_edge_match_never_guesses(body, patch):
    from patchling.applydiff import _apply_unified

    assert _apply_unified(body, patch, exact_positions=False, edge_context=True) is None


@pytest.mark.parametrize("side", ["leading", "trailing"])
def test_local_first_keeps_member_expression_on_unchanged_edge(tmp_path, monkeypatch, side):
    from patchling.applydiff import _lines_match

    edge = f"call_helper({side}_value, y23, x30, scale)"
    actual = "    const entry=items.find(item=>item.key===record.key)"
    quoted = actual.replace("record.key", "i")
    assert not _lines_match(actual, quoted)
    original = _EDGE_BODY.replace(edge, actual)
    patch = _EDGE_PATCH.replace(edge, quoted)
    path = tmp_path / "field.txt"
    path.write_text(original)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert invoke(monkeypatch, tmp_path, "apply", patch, ["--local-first", "--openai"]) == 0
    assert path.read_text() == original.replace("first", "revised first").replace("second", "revised second")


@pytest.mark.parametrize("other", [
    "query(item.key)",                       # short
    "const entry=items.find(item=>item.key!==record.key)",  # different operator
    "const entry=items.find(item=>other.key===record.key)",  # two names
    "const entry=items.find(item=>item.key===record.key())", # another call
    "const entry=items.find(item=>item.key===123456789)",    # literal
    "const entry=items.find(item=>item.key===the_entirely_unrelated_expression)",
])
def test_single_name_fallback_is_conservative(other):
    from patchling.applydiff import _single_name_drift

    quoted = "query(i)" if other.startswith("query") else "const entry=items.find(item=>item.key===i)"
    assert not _single_name_drift(quoted, other)


def _grouped_replacements():
    source = "record(task, paid ? 'paid' : delayed ? 'delayed' : 'pending')"
    quoted = "record(task, delayed ? 'delayed' : paid ? 'paid' : 'pending')"
    edge = "call_helper(leading_value, y23, x30, scale)"

    def names(s):
        return s.replace("first", "value = compute_value()").replace("second", "total = read_total()")

    return names(_EDGE_BODY.replace(edge, source)), names(_EDGE_PATCH.replace(edge, quoted))


@pytest.mark.parametrize("eol", ["\n", "\r\n"])
def test_local_first_preserves_reordered_edge_around_unique_edits(tmp_path, monkeypatch, eol):
    from patchling.applydiff import _lines_match

    original, patch = _grouped_replacements()
    assert not _lines_match(original.splitlines()[0], patch.splitlines()[3][1:])
    assert core._try_local_apply("field.txt", original, patch) is None
    path = tmp_path / "field.txt"
    path.write_bytes(original.replace("\n", eol).encode())
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert invoke(monkeypatch, tmp_path, "apply", patch, ["--local-first", "--openai"]) == 0
    expected = original.replace("value =", "revised value =").replace("total =", "revised total =")
    assert path.read_bytes() == expected.replace("\n", eol).encode()


@pytest.mark.parametrize("case", ["repeat", "short", "stale", "addition", "deletion", "interior", "other edge"])
def test_grouped_replacements_require_every_anchor(case):
    from patchling.applydiff import _apply_unified

    body, patch = _grouped_replacements()
    if case == "repeat":
        body += "total = read_total()\n"
    elif case == "short":
        body, patch = (s.replace("value = compute_value()", "value") for s in (body, patch))
    elif case == "stale":
        body = body.replace("read_total", "new_total")
    elif case == "addition":
        body = body.replace("total = read_total()\n", "")
        patch = patch.replace("-total = read_total()\n", "").replace("-11,9", "-11,8")
    elif case == "deletion":
        patch = patch.replace("+revised value = compute_value()\n", "").replace("+11,9", "+11,8")
    elif case == "interior":
        patch = patch.replace("between", "wrong")
    else:
        patch = patch.replace("trailing_value", "trailing_values")
    assert _apply_unified(body, patch, exact_positions=False, edge_context=True) is None


def test_local_first_keeps_ambiguous_drift_for_model(monkeypatch, tmp_path):
    original = _EDGE_BODY * 2
    path = tmp_path / "field.txt"
    path.write_text(original)
    patch = _EDGE_PATCH.replace("trailing_value", "trailing_values")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert invoke(monkeypatch, tmp_path, "apply", patch, ["--local-first", "--openai"]) == 1
    assert path.read_text() == original


@pytest.mark.parametrize("entrypoint", ["apply", "generate", "offline"])
def test_anchored_context_in_cli_modes(tmp_path, monkeypatch, entrypoint):
    # Without both exact anchors, the stale first row needs a model repair.
    original = ("use_current_settings()\nprepare_the_context()\nbefore()\n"
                "after()\nrelease_the_context()\nrestore_the_defaults()\ngo\nand\nend\n")
    patch = """--- a/a.txt
+++ b/a.txt
@@ -18,6 +18,7 @@
 }
 prepare_the_context()
 before()
+new_step()
 after()
 release_the_context()
 restore_the_defaults()
@@ -24,3 +25,3 @@
-go
+begin
 and
-end
+finish
"""
    path = tmp_path / "a.txt"
    path.write_bytes(original.encode())
    flags = ["--anchored-context", "--local-first"]
    if entrypoint == "offline":
        entrypoint = "apply"
        flags = ["--smart-match", "--anchored-context"]
        assert invoke(monkeypatch, tmp_path, entrypoint, patch, ["--check", "--smart-match"]) == 1
        assert invoke(monkeypatch, tmp_path, entrypoint, patch, ["--check", *flags]) == 0
        assert path.read_bytes() == original.encode()
        flags.append("--local-only")
    assert invoke(monkeypatch, tmp_path, entrypoint, patch, flags) == 0
    expected = original.replace("after()", "new_step()\nafter()").replace("go\nand\nend", "begin\nand\nfinish")
    assert path.read_bytes() == expected.encode()


@pytest.mark.parametrize("entrypoint,extra", [
    ("generate", ["--model-first"]), ("apply", ["--model-first"]), ("apply", ["--dumb"]),
    ("apply", ["--check"]), ("apply", ["--local-only"]),
])
def test_anchored_context_needs_a_local_matcher(tmp_path, monkeypatch, entrypoint, extra):
    with pytest.raises(SystemExit) as stopped:
        invoke(monkeypatch, tmp_path, entrypoint, change("a"), ["--anchored-context", *extra])
    assert stopped.value.code == 2


def test_saved_proposal_cannot_be_an_apply_target(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "kept.txt").write_text("old\n")
    diff = change("kept.txt") + "--- /dev/null\n+++ b/edits.patch\n@@ -0,0 +1 @@\n+wrong\n"
    assert invoke(monkeypatch, tmp_path, "generate", diff, ["--local-first", "--save-diff", "edits.patch"]) == 1
    assert (tmp_path / "edits.patch").read_text() == diff
    assert (tmp_path / "kept.txt").read_text() == "old\n"
