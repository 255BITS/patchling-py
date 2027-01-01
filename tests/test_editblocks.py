import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from patchling import apply_partial, smartapply, smartapply_detailed
from patchling.applydiff import apply_diff, apply_patch_to_content, parse_diff_per_file
from patchling.core import SmartApplyError, smart_apply_patch
from patchling.editblocks import header_pair


CASES = json.loads((Path(__file__).parent / "fixtures/parity/edit-blocks.json").read_text())["cases"]


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def unexpected_call(*args, **kwargs):
        pytest.fail("unexpected model call")
    monkeypatch.setattr("patchling.core.call_llm_for_apply_with_think_tool_available", unexpected_call)


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["id"])
def test_edit_blocks(case, tmp_path):
    original, diff = case["original"], case["diff"]
    snapshot = dict(original)
    patches = parse_diff_per_file(diff)
    assert [p for p, _ in patches] == case["paths"]
    refused = case.get("refused", False)
    for path, patch in patches:
        assert apply_patch_to_content(original.get(path, ""), patch) == (
            None if refused else case["expected"][path]
        )
    if refused:
        with pytest.raises(SmartApplyError):
            smartapply(diff, original)
    else:
        assert smartapply(diff, original) == case["expected"]
    assert original == snapshot

    for path, text in original.items():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode())
    assert apply_diff(tmp_path, diff) == (bool(patches) and not refused)
    actual = {p.relative_to(tmp_path).as_posix(): p.read_bytes().decode()
              for p in tmp_path.rglob("*") if p.is_file()}
    assert actual == case.get("expected", original)


def test_header_pair_at_end_of_input():
    lines = ["--- a/f\r", "+++ b/f\r"]
    assert [side[1] for side in header_pair(lines, 0)] == ["a/f", "b/f"]
    assert header_pair(lines[:1], 0) is None
    assert header_pair([], 0) is None
    assert header_pair(lines, -1) is None
    assert header_pair(lines, len(lines)) is None
    assert header_pair(lines, len(lines) + 1) is None


@pytest.mark.parametrize("command", ["", "python f.py\n"])
def test_diff_followed_by_an_unlabelled_command_fence(command):
    reply = (
        "```diff\n--- a/f.py\n+++ b/f.py\n@@ -1 +1 @@\n-old\n+new\n```\n"
        f"\nRun:\n```bash\n{command}```\n"
    )
    files = {"f.py": "old\n"}
    assert smartapply(reply, files, local_only=True) == {"f.py": "new\n"}
    result = apply_partial(reply, files)
    assert result.files == {"f.py": "new\n"}
    assert [hunk.status for hunk in result.hunks] == ["applied"]
    assert files == {"f.py": "old\n"}


def test_diff_fence_after_one_word_is_not_a_whole_file_replacement(tmp_path):
    body = "--- a/f\n+++ b/f\n@@ -1 +1 @@\n-old\n+new\n"
    fenced = "```diff\n" + body + "```"
    files = {"f": "old\n", "Patch": "preserve\n"}
    for path, text in files.items():
        (tmp_path / path).write_text(text)
    assert smartapply("f\n" + fenced, files) == {**files, "f": "new\n"}
    assert apply_diff(tmp_path, "Patch\n" + fenced)
    assert (tmp_path / "Patch").read_text() == "preserve\n"
    assert (tmp_path / "f").read_text() == "new\n"
    assert smartapply("`example.diff`\n" + fenced, {}) == {"example.diff": body}


def test_single_file_applier_accepts_unlabelled_search():
    assert apply_patch_to_content("old", "<<<<<<< SEARCH\nold\n=======\nnew\n>>>>>>> REPLACE") == "new"


def test_cli_reads_current_file_and_preserves_content(tmp_path):
    target = tmp_path / "a.txt"
    target.write_bytes(b"keep\r\nold\r\n")
    diff = "a.txt\n```\n<<<<<<< SEARCH\nold\n=======\n+++ /dev/null\n>>>>>>> REPLACE\n```"
    args = SimpleNamespace(beep=False)
    assert smart_apply_patch(tmp_path, diff, "", args, {"a.txt": "stale"}).ok
    assert target.read_bytes() == b"keep\r\n+++ /dev/null\r\n"
    assert not smart_apply_patch(tmp_path, diff, "", args).ok
    assert target.read_bytes() == b"keep\r\n+++ /dev/null\r\n"


@pytest.mark.parametrize("snapshot", ["old\n", b"old\n"])
def test_cli_whole_file_rejects_stale_snapshot(tmp_path, snapshot):
    target = tmp_path / "a.txt"
    target.write_bytes(b"local edit\n")
    diff = "a.txt\n```text\nreplacement\n```"
    args = SimpleNamespace(beep=False, local_first=True)
    result = smart_apply_patch(tmp_path, diff, "", args, {"a.txt": snapshot})
    assert not result.ok
    assert "changed since the prompt" in result.failures["a.txt"]
    assert target.read_bytes() == b"local edit\n"
    assert smart_apply_patch(tmp_path, diff, "", args, {"a.txt": "local edit\n"}).ok
    assert target.read_bytes() == b"replacement\n"


def test_filesystem_rejects_symlink_escaping_project(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "link").symlink_to(tmp_path, target_is_directory=True)
    diff = "link/out.txt\n```\nescape\n```"
    assert not apply_diff(project, diff)
    assert not smart_apply_patch(project, diff, "", SimpleNamespace(beep=False)).ok
    assert not (tmp_path / "out.txt").exists()


def test_failed_dumb_attempt_leaves_earlier_files_available_for_retry(tmp_path):
    a = tmp_path / "a"
    a.write_text("old\n")
    diff = "a\n<<<<<<< SEARCH\nold\n=======\nold\nnew\n>>>>>>> REPLACE\nb\n<<<<<<< SEARCH\nx\n=======\ny\n>>>>>>> REPLACE"
    assert not apply_diff(tmp_path, diff)
    assert a.read_text() == "old\n"
    assert not (tmp_path / "b").exists()


def test_detailed_outcomes():
    diff = "a\n```text\n+++ /dev/null\n```\nb\n<<<<<<< SEARCH\nmissing\n=======\nnew\n>>>>>>> REPLACE"
    output = smartapply_detailed(diff, {"b": "old"})
    assert output.files == {"a": "+++ /dev/null\n", "b": "old"}
    assert [outcome.status for outcome in output.results] == ["clean", "failed"]
