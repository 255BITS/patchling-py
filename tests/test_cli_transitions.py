"""Exercise the boundaries between selecting inputs, previewing, checking and writing."""

from http.client import IncompleteRead
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock

import pytest

from patchling import core, gptpatch, apply_diff, load_project_files

EDIT = "--- a/note.txt\n+++ b/note.txt\n@@ -1 +1 @@\n-before\n+after\n"
CREATE = "--- /dev/null\n+++ b/new.txt\n@@ -0,0 +1 @@\n+new\n"
DELETE = "--- a/gone.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-old\n"


@pytest.fixture(autouse=True)
def workspace(tmp_path, monkeypatch, fake_tiktoken):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(core.shutil, "which", lambda _: None)
    monkeypatch.setattr(core, "call_llm_for_diff", Mock(side_effect=AssertionError("unexpected generation")))
    monkeypatch.setattr(core, "smart_apply_patch", Mock(side_effect=AssertionError("unexpected model fallback")))
    monkeypatch.setattr(gptpatch, "smart_apply_patch", core.smart_apply_patch)
    monkeypatch.setattr(core, "VERBOSE", False)
    return tmp_path


def cli(monkeypatch, *args, apply=False):
    monkeypatch.setattr(sys, "argv", ["patchling-apply" if apply else "patchling", *args, "--nobeep"])
    try:
        return gptpatch.main() if apply else core.main()
    except SystemExit as exc:
        return exc.code


@pytest.mark.parametrize("reply,reason", [("unknown", "uncertain"), (401, "HTTP 401")])
@pytest.mark.parametrize("mode", ["--call", "--apply"])
def test_filter_stops_before_unusable_generation(monkeypatch, capsys, reply, reason, mode):
    Path("one.py").write_text("one")
    Path("two.py").write_text("two")
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "test")

    def answer(**kwargs):
        if reply == 401:
            error = RuntimeError("denied")
            error.status_code = 401
            raise error
        return {"choices": [{"message": {"content": reply}}]}

    request = Mock(side_effect=answer)
    monkeypatch.setattr(core, "call_llm", request)
    assert cli(monkeypatch, "edit", mode, "--filter-relevant", "--filter-concurrency", "1",
               "--filter-decisions", "report.json") == 1
    assert reason in capsys.readouterr().out
    assert request.call_count == (1 if reply == 401 else 2)
    core.call_llm_for_diff.assert_not_called()
    core.smart_apply_patch.assert_not_called()
    assert not Path("diff.patch").exists()
    assert Path("report.json").is_file()


def test_clear_no_answers_allow_a_goal_only_creation(monkeypatch, capsys):
    Path("old.txt").write_text("leave this alone")
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "test")
    monkeypatch.setattr(core, "call_llm", lambda **kwargs: {"choices": [{"message": {"content": "no"}}]})
    generate = Mock(return_value=("", CREATE, 1, 1, 2))
    monkeypatch.setattr(core, "call_llm_for_diff", generate)
    assert cli(monkeypatch, "add new.txt", "--filter-relevant", "--call") == 0
    assert "from the goal without source files" in capsys.readouterr().out
    assert generate.call_args.args[2] == ""
    assert Path("diff.patch").read_text() == CREATE
    assert not Path("new.txt").exists()
    assert Path("old.txt").read_text() == "leave this alone"


def test_scan_uses_given_root_git_patterns_and_explicit_overrides(workspace, monkeypatch):
    project = workspace / "checkout"
    src = project / "src"
    src.mkdir(parents=True)
    (project / ".gitignore").write_text("build\n*.py\n!src/keep.py\n")
    (project / ".gptignore").write_text("src/ignored.txt\n")
    for name in ("build", "rebuild.txt", "drop.py", "keep.py", ".hidden", "ignored.txt"):
        (src / name).write_bytes(b"text\r\n")
    assert load_project_files(project, project) == [
        (str(src / "keep.py"), "text\r\n"), (str(src / "rebuild.txt"), "text\r\n"),
    ]
    monkeypatch.chdir(project)
    assert cli(monkeypatch, "goal", "src", "src/keep.py", "src/ignored.txt") == 0
    text = Path("prompt.txt").read_bytes()
    assert text.count(b"keep.py") == 1
    assert b"ignored.txt" in text and b"rebuild.txt" in text and b"text\r\n" in text
    assert b".hidden" not in text and b"drop.py" not in text


def test_scan_skips_cycles_and_links(workspace):
    src = workspace / "src"
    src.mkdir()
    (workspace / "private.txt").write_text("elsewhere")
    try:
        (src / "loop").symlink_to(src, target_is_directory=True)
        (src / "link.txt").symlink_to(workspace / "private.txt")
    except OSError:
        pytest.skip("symlinks unavailable")
    assert load_project_files(src, workspace) == []


@pytest.mark.parametrize("flags", [
    ("--filter-skip-pattern", "private*"), ("--filter-model", "example"),
    ("--filter-no-skip-generated",), ("--filter-max-tokens", "0"),
    ("--filter-oversize", "exclude"), ("--filter-concurrency", "8"),
    ("--filter-binary", "exclude"), ("--filter-cache", "cache.json"),
])
def test_filter_options_never_silently_send_an_unfiltered_prompt(flags, monkeypatch, capsys):
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "fixture")
    Path("private.txt").write_text("excluded")
    assert cli(monkeypatch, "goal", "--call", *flags) == 2
    assert f"Add --filter-relevant to use {flags[0]}" in capsys.readouterr().err
    core.call_llm_for_diff.assert_not_called()


@pytest.mark.parametrize("flags", [
    ("--filter-decisions", ""), ("--filter-skip-pattern", "  "),
    ("--filter-cache", "  "), ("--model", " "), ("--applymodel", " "),
])
def test_blank_provider_or_output_settings_stop_before_calls(flags, monkeypatch):
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "fixture")
    classify = Mock()
    monkeypatch.setattr(core, "_apply_relevance_filter", classify)
    assert cli(monkeypatch, "goal", "--filter-relevant", "--apply", *flags) == 2
    classify.assert_not_called()
    core.call_llm_for_diff.assert_not_called()


@pytest.mark.parametrize("reason", [
    "missing", "non-text", "url", "truncated", "same output", "existing output",
    "nested outputs", "invalid parent",
])
def test_invalid_input_stops_before_filter_or_generation(reason, monkeypatch):
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "test")
    filter_call = Mock(side_effect=AssertionError("unexpected filtering"))
    monkeypatch.setattr(core, "_apply_relevance_filter", filter_call)
    failure = IncompleteRead(b"partial", 4) if reason == "truncated" else OSError("offline")
    monkeypatch.setattr("urllib.request.urlopen", Mock(side_effect=failure))
    Path("src.txt").write_text("keep")
    Path("bad").write_bytes(b"\xff")
    args = {
        "missing": ["src.txt", "typo"],
        "non-text": ["bad"],
        "url": ["--prepend", "https://example.test/style"],
        "truncated": ["--prepend", "https://example.test/style"],
        "same output": ["--filter-cache", "out", "--filter-decisions", "./out"],
        "existing output": ["--filter-decisions", "src.txt"],
        "nested outputs": ["--filter-cache", "data/cache", "--filter-decisions", "data"],
        "invalid parent": ["--filter-cache", "src.txt/out"],
    }[reason]
    assert cli(monkeypatch, "goal", "--filter-relevant", "--call", *args) == 1
    assert Path("src.txt").read_text() == "keep"
    assert not Path("diff.patch").exists()
    filter_call.assert_not_called()
    core.call_llm_for_diff.assert_not_called()


def test_existing_preview_without_clipboard_stops_before_paid_filter(monkeypatch):
    Path("prompt.txt").write_text("previous")
    classify = Mock()
    monkeypatch.setattr(core, "_apply_relevance_filter", classify)
    assert cli(monkeypatch, "goal", "--filter-relevant") == 1
    assert Path("prompt.txt").read_text() == "previous"
    classify.assert_not_called()


def test_clipboard_failure_cannot_overwrite_previous_preview(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(core.shutil, "which", lambda _: "wl-copy")
    copy = Mock(side_effect=subprocess.CalledProcessError(1, "wl-copy"))
    monkeypatch.setattr(subprocess, "run", copy)
    Path("prompt.txt").write_text("previous preview")
    assert cli(monkeypatch, "new goal") == 1
    assert Path("prompt.txt").read_text() == "previous preview"
    Path("prompt.txt").unlink()
    assert cli(monkeypatch, "new goal") == 0
    assert "new goal" in Path("prompt.txt").read_text()
    assert copy.call_count == 2


def test_previous_reports_are_excluded_from_the_next_filter(monkeypatch):
    Path("cache.json").write_text('{"version":1,"entries":{}}')
    Path("report.json").write_text('{"files":[],"decisions":[]}')
    Path("source").write_text("alpha")
    capture = Mock(return_value=[])
    monkeypatch.setattr(core, "_apply_relevance_filter", capture)
    assert cli(monkeypatch, "goal", "--filter-relevant", "--filter-cache", "cache.json",
               "--filter-decisions", "report.json") == 0
    assert capture.call_args.args[0] == [("source", "alpha")]


def test_check_then_apply_then_noop(monkeypatch, capsys):
    Path("note.txt").write_text("before\n")
    Path("change.patch").write_text(EDIT + CREATE + DELETE)
    assert cli(monkeypatch, "--check", "change.patch", apply=True) == 0
    assert Path("note.txt").read_text() == "before\n"
    assert not Path("new.txt").exists()
    assert cli(monkeypatch, "change.patch", "--local-only", apply=True) == 0
    assert Path("note.txt").read_text() == "after\n"
    assert Path("new.txt").read_text() == "new\n"
    for mode in ["--check", "--dumb", "--local-only"]:
        assert cli(monkeypatch, mode, "--diff", CREATE + DELETE, apply=True) == 0
        assert "No changes needed" in capsys.readouterr().out
    assert apply_diff(".", CREATE + DELETE) is False
    core.smart_apply_patch.assert_not_called()


@pytest.mark.parametrize("mode", ["--check", "--local-only"])
def test_unmatched_hunk_does_not_partially_write_or_call_a_model(mode, monkeypatch):
    Path("note.txt").write_text("stale\n")
    assert cli(monkeypatch, mode, "--diff", CREATE + EDIT, apply=True) == 1
    assert not Path("new.txt").exists()
    assert Path("note.txt").read_text() == "stale\n"
    core.smart_apply_patch.assert_not_called()


def test_bad_project_or_patch_returns_a_readable_failure(monkeypatch):
    Path("bad").write_bytes(b"\xff")
    for args in [("bad",), (".",), ("missing",), ("--diff", DELETE, "--project-dir", "typo")]:
        assert cli(monkeypatch, *args, apply=True) == 1
    assert not Path("typo").exists()
    core.smart_apply_patch.assert_not_called()


def test_provider_failure_leaves_no_saved_proposal(monkeypatch, capsys):
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "test")
    core.call_llm_for_diff.side_effect = core.IncompleteCompletionError("length limit")
    assert cli(monkeypatch, "goal", "--call") == 1
    assert not Path("diff.patch").exists()
    assert "length limit" in capsys.readouterr().out
    core.smart_apply_patch.assert_not_called()


@pytest.mark.parametrize("mode", ["--check", "--local-only", "--dumb"])
@pytest.mark.parametrize("diff", [
    EDIT + EDIT.replace("note.txt", "./note.txt"),
    CREATE.replace("new.txt", "note.txt/child.txt"),
    CREATE + CREATE.replace("new.txt", "new.txt/child.txt"),
    CREATE.replace("new.txt", "new.txt/child.txt") + CREATE,
])
def test_disk_target_conflicts_never_write_or_fall_back(monkeypatch, mode, diff):
    Path("note.txt").write_text("before\n")
    assert cli(monkeypatch, mode, "--diff", diff, apply=True) == 1
    assert Path("note.txt").read_text() == "before\n"
    assert not Path("new.txt").exists()
    core.smart_apply_patch.assert_not_called()


@pytest.mark.parametrize("mode", [(), ("--call",), ("--apply",)])
def test_large_scan_confirms_before_filtering(monkeypatch, mode, capsys):
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "fixture")
    Path("large.txt").write_text("large\n" * 2000)
    answer = Mock(side_effect=EOFError)
    monkeypatch.setattr("builtins.input", answer)
    classify = Mock(side_effect=AssertionError("unexpected filter request"))
    monkeypatch.setattr(core, "_apply_relevance_filter", classify)
    assert cli(monkeypatch, "goal", "--filter-relevant", *mode) == 0
    answer.assert_called_once()
    assert "Request canceled" in capsys.readouterr().out
    classify.assert_not_called()
    core.call_llm_for_diff.assert_not_called()
    assert not Path("prompt.txt").exists() and not Path("diff.patch").exists()


@pytest.mark.parametrize("args,expected", [((), 1), (("--nowarn",), 0), (("large.txt",), 0)])
def test_large_scan_confirmed_only_once(monkeypatch, args, expected):
    Path("large.txt").write_text("large\n" * 2000)
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "fixture")
    answer = Mock(return_value="yes")
    monkeypatch.setattr("builtins.input", answer)
    monkeypatch.setattr(core, "_apply_relevance_filter", lambda files, *_: files)
    monkeypatch.setattr(core, "call_llm_for_diff", Mock(return_value=("", CREATE, 1, 1, 2)))
    assert cli(monkeypatch, "goal", *args, "--filter-relevant", "--call") == 0
    assert answer.call_count == expected
    assert Path("diff.patch").read_text() == CREATE
