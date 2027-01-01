"""Exercise the boundaries between selecting inputs, previewing, checking and writing."""

from http.client import IncompleteRead
import json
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


@pytest.mark.parametrize("empty", ["", "  "])
def test_blank_path_never_substitutes_the_working_directory(empty, monkeypatch):
    Path("note.txt").write_text("before\n")
    Path("other.txt").write_text("outside the intended selection")
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "test")
    scan = Mock(side_effect=AssertionError("unexpected directory scan"))
    monkeypatch.setattr(core, "load_project_files", scan)
    assert cli(monkeypatch, "edit", "note.txt", empty, "--call") == 2
    assert cli(monkeypatch, "edit", empty, "--filter-relevant") == 2
    assert cli(monkeypatch, "--local-only", "--project-dir", empty, "--diff", EDIT, apply=True) == 2
    scan.assert_not_called()
    core.call_llm_for_diff.assert_not_called()
    assert not apply_diff(empty, EDIT)
    with pytest.raises(ValueError, match="directory"):
        core.save_files({"note.txt": "after\n"}, empty)
    with pytest.raises(ValueError, match="directory"):
        load_project_files(empty, ".")
    assert Path("note.txt").read_text() == "before\n"
    assert cli(monkeypatch, "--local-only", "--project-dir", ".", "--diff", EDIT, apply=True) == 0
    assert Path("note.txt").read_text() == "after\n"


def test_preview_help_explains_cost_and_file_selection(monkeypatch, capsys):
    assert cli(monkeypatch, "--help") == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "Omitting paths scans the current directory" in help_text
    assert "Even a preview can send source text" in help_text
    assert "Repair can still use files omitted from the prompt" in help_text


@pytest.mark.parametrize("mode", ["--call", "--apply"])
def test_prose_reply_without_usage_is_not_a_free_proposal(monkeypatch, capsys, mode):
    Path("note.txt").write_text("before\n")
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "test")
    core.call_llm_for_diff.side_effect = None
    core.call_llm_for_diff.return_value = ("No changes.", "", 0, 0, 0)
    assert cli(monkeypatch, "edit", "note.txt", mode) == 1
    out = capsys.readouterr().out
    assert "Generation token count unavailable" in out and "0 tokens" not in out
    assert "No diff returned. No proposal saved or applied." in out
    assert "> No changes." in out and "Diff generated." not in out and "\a" not in out
    assert not Path("diff.patch").exists() and Path("note.txt").read_text() == "before\n"
    core.smart_apply_patch.assert_not_called()


def test_exclusions_are_skipped_before_reading(workspace, monkeypatch):
    Path("notes").mkdir()
    Path("notes/hidden").write_text("do not send")
    Path("keep").write_text("send")
    real_read = Path.read_bytes

    def read(path):
        assert path.name != "hidden"
        return real_read(path)

    monkeypatch.setattr(Path, "read_bytes", read)
    for excluded in ("notes", workspace / "notes", ["notes/hidden"]):
        assert load_project_files(".", ".", exclude_paths=excluded) == [(str(workspace / "keep"), "send")]
    assert load_project_files("notes", ".", exclude_paths=["notes"]) == []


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


@pytest.mark.parametrize("root", ["src/../src", "other/../src", "src/sub/.."])
def test_parent_components_neither_hide_wanted_files_nor_bypass_exclusions(workspace, monkeypatch, root):
    Path("src/sub").mkdir(parents=True)
    Path("other").mkdir()
    Path("src/keep.py").write_text("wanted")
    Path("src/private.py").write_text("private")
    Path(".gptignore").write_text("/src/private.py\n")
    assert load_project_files(root, "other/..") == [(str(workspace / "src/keep.py"), "wanted")]
    assert load_project_files(root, ".", exclude_paths=["src/keep.py"]) == []
    assert cli(monkeypatch, "goal", root, "src/sub/../keep.py") == 0
    text = Path("prompt.txt").read_text()
    assert text.count(f"File: {Path('src/keep.py')}") == 1
    assert "wanted" in text and "private" not in text


def test_link_parent_cannot_select_one_file_and_authorize_another(workspace, monkeypatch, capsys):
    Path("src/sub").mkdir(parents=True)
    Path("src/note.txt").write_text("before\n")
    Path("note.txt").write_text("before\n")
    try:
        Path("via").symlink_to("src/sub", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "test")
    classify = Mock(side_effect=AssertionError("unexpected filter request"))
    monkeypatch.setattr(core, "call_llm", classify)
    assert Path("via/../note.txt").samefile("src/note.txt")
    for path, direct in (("via/..", "src"), ("via/../note.txt", "src/note.txt")):
        assert cli(monkeypatch, "edit", path, "--apply", "--filter-relevant") == 1
        assert f"Use the direct path {str(workspace / direct)!r}" in capsys.readouterr().out
    with pytest.raises(ValueError, match="directory link"):
        load_project_files("via/..", ".")
    with pytest.raises(ValueError, match="directory link"):
        load_project_files("src", "via/..")
    classify.assert_not_called()
    core.call_llm_for_diff.assert_not_called()
    core.smart_apply_patch.assert_not_called()
    assert Path("src/note.txt").read_text() == Path("note.txt").read_text() == "before\n"
    assert cli(monkeypatch, "edit", "src/note.txt") == 0
    assert f"File: {Path('src/note.txt')}" in Path("prompt.txt").read_text()


def test_missing_directory_before_parent_cannot_broaden_a_scan(workspace):
    Path("private.py").write_text("must not be selected")
    with pytest.raises(ValueError, match="directory not found"):
        load_project_files("missing/..", ".")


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
    Path("cache.json.lock").mkdir()
    Path("cache.json.lock/claim.json").write_text("bookkeeping")
    Path("report.json").write_text('{"files":[],"decisions":[]}')
    Path("source").write_text("alpha")
    capture = Mock(return_value=[])
    monkeypatch.setattr(core, "_apply_relevance_filter", capture)
    assert cli(monkeypatch, "goal", "--filter-relevant", "--filter-cache", "cache.json",
               "--filter-decisions", "report.json") == 0
    assert capture.call_args.args[0] == [("source", "alpha")]


@pytest.mark.parametrize("path", ["cache.lock", "cache.lock/decisions.json", "cache/decisions"])
def test_filter_does_not_send_before_detecting_cache_conflicts(monkeypatch, path):
    Path("note.txt").write_text("before\n")
    classify = Mock()
    monkeypatch.setattr(core, "_apply_relevance_filter", classify)
    assert cli(monkeypatch, "edit", "--filter-relevant", "--filter-cache", "cache",
               "--filter-decisions", path) == 1
    assert not Path("cache").exists() and not Path("cache.lock").exists()
    classify.assert_not_called()


@pytest.mark.parametrize("previous", [None, '{"files":[],"decisions":[]}'])
def test_filter_cannot_overwrite_a_later_draft(monkeypatch, previous):
    Path("note.txt").write_text("before\n")
    report = Path("report.json")
    if previous is not None:
        report.write_text(previous)
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "test")

    def answer(**kwargs):
        report.write_text('{"files":["another project"],"decisions":[]}')
        return {"choices": [{"message": {"content": "yes"}}]}

    monkeypatch.setattr(core, "call_llm", answer)
    assert cli(monkeypatch, "edit", "note.txt", "--filter-relevant",
               "--filter-decisions", str(report), "--call") == 1
    core.call_llm_for_diff.assert_not_called()
    assert json.loads(report.read_text())["files"] == ["another project"]
    assert not list(Path(".").glob(".patchling-*"))
    monkeypatch.setattr(core, "call_llm", lambda **kwargs: {"choices": [{"message": {"content": "yes"}}]})
    assert cli(monkeypatch, "edit", "note.txt", "--filter-relevant", "--filter-decisions", str(report)) == 0
    assert json.loads(report.read_text())["files"] == ["note.txt"]


def test_cli_cache_merges_other_writers_but_preserves_unrelated_files():
    path = Path("cache.json")
    cache = core._cli_cache(path)
    cache.put("new", {"decision": "yes"})
    path.write_text("manual notes")
    cache.flush()
    assert path.read_text() == "manual notes"
    path.write_text('{"version":1,"entries":{"concurrent":{"decision":"no"}}}')
    cache.flush()
    assert json.loads(path.read_text())["entries"] == {"new": {"decision": "yes"}, "concurrent": {"decision": "no"}}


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
    output = capsys.readouterr().out
    assert "Request canceled" in output and "Filtering can send" in output
    assert ("change files on disk" in output) is ("--apply" in mode)
    assert ("saves a proposal" in output) is ("--call" in mode)
    classify.assert_not_called()
    core.call_llm_for_diff.assert_not_called()
    assert not Path("prompt.txt").exists() and not Path("diff.patch").exists()


@pytest.mark.parametrize("args,expected", [((), 1), (("--nowarn",), 0), (("large.txt",), 0)])
def test_large_scan_confirmed_only_once(monkeypatch, args, expected):
    Path("large.txt").write_text("large\n" * 2000)
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "fixture")
    answer = Mock(return_value="yes")
    monkeypatch.setattr("builtins.input", answer)
    monkeypatch.setattr(core, "_apply_relevance_filter", lambda files, *_, **kwargs: files)
    monkeypatch.setattr(core, "call_llm_for_diff", Mock(return_value=("", CREATE, 1, 1, 2)))
    assert cli(monkeypatch, "goal", *args, "--filter-relevant", "--call") == 0
    assert answer.call_count == expected
    assert Path("diff.patch").read_text() == CREATE


def test_save_diff_survives_failed_apply_unchanged(monkeypatch):
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "test")
    Path("note.txt").write_text("before\n")
    Path("artifacts").mkdir()
    generated = EDIT + "--- /dev/null\n+++ b/flags\n@@ -0,0 +1 @@\n+spaces  \n"
    target = Path("artifacts/attempt.patch")
    core.call_llm_for_diff.side_effect = None
    core.call_llm_for_diff.return_value = ("answer", generated, 20, 13, 33)

    def reject(root, patch, *args, **kwargs):
        assert target.read_bytes() == generated.encode() == patch.encode()
        return core.SmartApplyResult(error="test refusal")

    core.smart_apply_patch.side_effect = reject
    assert cli(monkeypatch, "edit", "note.txt", "--apply", "--save-diff", str(target)) == 1
    core.smart_apply_patch.assert_called_once()
    assert target.read_bytes() == generated.encode()
    assert Path("note.txt").read_text() == "before\n"
    assert not Path("diff.patch").exists()
    if sys.platform != "win32":
        assert target.stat().st_mode & 0o077 == 0


def test_call_custom_output_leaves_previous_diff_alone(monkeypatch):
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "test")
    Path("diff.patch").write_text("prior\n")
    Path("note.txt").write_text("before\n")
    core.call_llm_for_diff.side_effect = None
    core.call_llm_for_diff.return_value = ("reply", EDIT, 1, 2, 3)
    assert cli(monkeypatch, "edit", "note.txt", "--call", "--save-diff", "next.patch") == 0
    assert Path("next.patch").read_text() == EDIT
    assert Path("diff.patch").read_text() == "prior\n"
    core.smart_apply_patch.assert_not_called()


@pytest.mark.parametrize("opts,status", [
    ([], 2), (["--apply"], 1), (["--call"], 1),
    (["--apply", "--filter-relevant", "--filter-cache", "proposed.patch"], 1),
    (["--call", "--filter-relevant", "--filter-decisions", "./proposed.patch"], 1),
])
def test_save_diff_rejects_output_conflicts_before_payment(monkeypatch, opts, status):
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "test")
    Path("note.txt").write_text("before\n")
    if len(opts) == 1:
        Path("proposed.patch").write_text("existing proposal\n")
    assert cli(monkeypatch, "edit", "note.txt", *opts, "--save-diff", "proposed.patch") == status
    if len(opts) == 1:
        assert Path("proposed.patch").read_text() == "existing proposal\n"
    core.call_llm_for_diff.assert_not_called()
    core.smart_apply_patch.assert_not_called()


@pytest.mark.parametrize("path,status", [(" ", 2), ("missing/attempt.patch", 1), ("link.patch", 1)])
def test_save_diff_bad_path_is_local(monkeypatch, path, status):
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "test")
    Path("note.txt").write_text("before\n")
    Path("link.patch").symlink_to("future.patch")
    assert cli(monkeypatch, "edit", "note.txt", "--apply", "--save-diff", path) == status
    core.call_llm_for_diff.assert_not_called()
    assert not Path("future.patch").exists()


def test_save_diff_race_aborts_before_apply(monkeypatch):
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "test")
    Path("note.txt").write_text("before\n")

    def generate(*args, **kwargs):
        Path("race.patch").write_text("other process\n")
        return "reply", EDIT, 1, 2, 3

    core.call_llm_for_diff.side_effect = generate
    assert cli(monkeypatch, "edit", "note.txt", "--apply", "--save-diff", "race.patch") == 1
    core.smart_apply_patch.assert_not_called()
    assert Path("race.patch").read_text() == "other process\n"
    assert not list(Path.cwd().glob(".patchling-*"))
    assert Path("note.txt").read_text() == "before\n"


@pytest.mark.parametrize("filter_args,task", [
    ([], "issue-412"),
    (["--filter-task", "bridge-lookup"], "bridge-lookup"),
])
def test_chat_filter_task_does_not_replace_generation_goal(monkeypatch, filter_args, task):
    Path("note.txt").write_text("before\n")
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "test")
    classify = Mock(return_value={"choices": [{"message": {"content": "yes"}}]})
    generate = Mock(return_value=("", EDIT, 1, 1, 2))
    monkeypatch.setattr(core, "call_llm", classify)
    monkeypatch.setattr(core, "call_llm_for_diff", generate)
    assert cli(monkeypatch, "issue-412", "note.txt", "--call", "--filter-relevant", *filter_args) == 0
    question = classify.call_args.kwargs["messages"][-1]["content"]
    assert question.startswith("Task:\n" + task + "\n")
    if filter_args:
        assert "issue-412" not in question
    assert generate.call_args.args[1] == "issue-412"
    assert "before" in generate.call_args.args[2]


@pytest.mark.parametrize("flags,code", [
    (["--filter-task", "narrow"], 2),
    (["--filter-relevant", "--filter-task", "  "], 2),
    (["--filter-budget-bytes", "12"], 2),
    (["--filter-keep", "one"], 2),
    (["--filter-relevant", "--filter-budget-bytes", "0"], 2),
    (["--filter-relevant", "--filter-budget-bytes", "-2"], 2),
    (["--filter-relevant", "--filter-keep", "  "], 2),
    (["--filter-no-score-kept", "--filter-keep", "one"], 2),
    (["--filter-relevant", "--filter-no-score-kept"], 2),
    (["--filter-skip-over-budget"], 2),
    (["--filter-relevant", "--filter-skip-over-budget"], 2),
    (["--filter-relevant", "--filter-skip-over-budget", "--filter-budget-bytes", "4"], 1),
    (["--filter-relevant", "--filter-no-score-kept", "--filter-keep", "absent"], 1),
    (["--filter-relevant", "--filter-no-score-kept", "--filter-keep", "one", "--filter-budget-bytes", "2"], 1),
    (["--filter-relevant", "--filter-keep", "absent"], 1),
    (["--filter-relevant", "--filter-keep", "one", "--filter-budget-bytes", "2"], 1),
    (["--filter-relevant", "--filter-keep", "one", "--filter-skip-pattern", "one"], 1),
    (["--filter-relevant", "--filter-keep", "one", "--filter-max-bytes", "1",
      "--filter-oversize", "exclude"], 1),
])
def test_unusable_filter_limits_stop_before_paid_calls(monkeypatch, flags, code):
    Path("one").write_text("hello")
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "test")
    request = Mock(side_effect=AssertionError("unexpected classifier"))
    monkeypatch.setattr(core, "call_llm", request)
    assert cli(monkeypatch, "edit", "one", "--call", *flags) == code
    request.assert_not_called()
    core.call_llm_for_diff.assert_not_called()


@pytest.mark.parametrize("response,extra,expected", [
    ("yes", [], "No relevant file fits"),
    ("?", [], "Required files need"),
    ("yes", ["--filter-max-bytes", "1", "--filter-oversize", "include"], "Required files need"),
    ("yes", ["--filter-skip-over-budget", "--filter-max-bytes", "1",
             "--filter-oversize", "include"], "Required files need"),
])
def test_budget_cannot_silently_discard_every_file(monkeypatch, capsys, response, extra, expected):
    Path("one").write_text("hello")
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "test")
    monkeypatch.setattr(core, "call_llm", lambda **kw: {"choices": [{"message": {"content": response}}]})
    assert cli(monkeypatch, "edit", "one", "--call", "--filter-relevant",
               "--filter-budget-bytes", "3", *extra) == 1
    assert expected in capsys.readouterr().out
    core.call_llm_for_diff.assert_not_called()


def test_chat_budget_reserves_uncertain_answers_then_uses_input_order(monkeypatch):
    files = {p: p * 4 for p in "abc"}
    for p, body in files.items():
        Path(p).write_text(body)
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "test")
    replies = iter(["yes", "yes", "unclear"])
    monkeypatch.setattr(core, "call_llm", lambda **kw: {"choices": [{"message": {"content": next(replies)}}]})
    generate = Mock(return_value=("", CREATE, 1, 1, 2))
    monkeypatch.setattr(core, "call_llm_for_diff", generate)
    target = core._cli_files_content([("a", files["a"]), ("c", files["c"])])
    assert cli(monkeypatch, "edit", *files, "--call", "--filter-relevant", "--filter-concurrency", "1",
               "--filter-budget-bytes", str(len(target.encode("utf-8")))) == 0
    assert generate.call_args.args[2] == target


@pytest.mark.parametrize("flags, code, message", [
    ([], 1, "does not match the current file. The patch is already applied. No files written."),
    (["--smart-match"], 1, "The added lines may already be there. The patch is already applied. No files written."),
    (["--smart-match", "--anchored-context"], 0, "Patch is already applied. No changes needed."),
    (["--smart-match", "--anchored-context", "--diagnostics"], 0, "Patch is already applied. No changes needed."),
])
def test_check_says_that_a_patch_is_already_applied(monkeypatch, capsys, flags, code, message):
    diff = "--- a/note.txt\n+++ b/note.txt\n@@ -1,3 +1,3 @@\n a\n-old\n+new\n c\n"
    Path("note.txt").write_text("a\nnew\nc\nd\n")
    assert cli(monkeypatch, "--check", *flags, "--diff", diff, apply=True) == code
    printed = "".join(capsys.readouterr())
    assert message in printed
    # One hunk is still missing.
    cli(monkeypatch, "--check", *flags, "--diff", diff + "@@ -4 +4 @@\n-d\n+D\n", apply=True)
    assert "already applied" not in "".join(capsys.readouterr())
    assert Path("note.txt").read_text() == "a\nnew\nc\nd\n"
    core.smart_apply_patch.assert_not_called()


@pytest.mark.parametrize("flags", [["--check"], ["--local-only"], ["--check", "--diagnostics"]])
def test_a_repeated_insertion_names_the_cause(monkeypatch, capsys, flags):
    Path("note.txt").write_text("a\nnew\n")
    diff = "--- a/note.txt\n+++ b/note.txt\n@@ -1 +1,2 @@\n a\n+new\n"
    assert cli(monkeypatch, *flags, "--smart-match", "--anchored-context", "--diff", diff, apply=True) == 1
    assert "Several places fit a hunk, or its added lines are already there." in "".join(capsys.readouterr())
    assert Path("note.txt").read_text() == "a\nnew\n"
