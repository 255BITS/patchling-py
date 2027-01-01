import asyncio
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.server.fastmcp.exceptions import ToolError
from patchling_mcp import patches, server, workspace

DIFF = "--- a/note.txt\n+++ b/note.txt\n@@ -1 +1 @@\n-old\n+new\n"


@pytest.fixture
def work(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    (root / "note.txt").write_bytes(b"old\n")
    for name in list(os.environ):
        if name.startswith(("PATCHLING_", "GPTDIFF_")):
            monkeypatch.delenv(name)
    fd = workspace.open_root(root)
    mcp = server.create_server(fd)

    def call(name, **arguments):
        _, value = asyncio.run(mcp.call_tool(name, arguments))
        return value

    try:
        yield root, call
    finally:
        os.close(fd)


def test_disk_and_memory_are_distinct(work):
    root, call = work
    note = root / "note.txt"
    note.chmod(0o750)
    assert call("apply_patch", diff=DIFF, files={"note.txt": "old\n"}) == {
        "changed": ["note.txt"],
        "methods": {"note.txt": "exact"},
        "files": {"note.txt": "new\n"},
    }
    assert note.read_text() == "old\n"
    assert call("apply_patch", diff=DIFF, paths=["note.txt"]) == {
        "changed": ["note.txt"], "methods": {"note.txt": "exact"}}
    assert note.read_bytes() == b"new\n"
    assert note.stat().st_mode & 0o777 == 0o750


def test_new_and_deleted_nested_paths(work):
    root, call = work
    (root / "src").mkdir()
    diff = (
        "diff --git a/src/new file b/src/new file\nnew file mode 100644\n"
        "--- /dev/null\n+++ b/src/new file\n@@ -0,0 +1 @@\n+value\n"
        "--- a/note.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-old\n"
    )
    call("apply_patch", diff=diff, paths=["src/new file", "note.txt"])
    assert (root / "src/new file").read_bytes() == b"value\n"
    assert not (root / "note.txt").exists()
    assert call("apply_patch", diff=diff, files={"src/new file": None, "note.txt": "old\n"})[
        "files"
    ] == {"src/new file": "value\n"}


def test_standard_git_semantics(work):
    _, call = work
    diff = "--- a/note.txt\n+++ b/note.txt\n@@ -1,0 +2 @@\n+inserted\n"
    result = call("apply_patch", diff=diff, files={"note.txt": "first\r\nlast\r\n"})
    assert result["files"] == {"note.txt": "first\r\ninserted\r\nlast\r\n"}
    diff = DIFF.replace("-old\n", "-old\n\\ No newline at end of file\n")
    assert call("apply_patch", diff=diff, files={"note.txt": "old"})["files"]["note.txt"] == "new\n"


def test_literal_deletion_marker_is_text(work):
    _, call = work
    diff = DIFF.replace("+new", "++++ /dev/null")
    result = call("apply_patch", diff=diff, files={"note.txt": "old\n"})
    assert result["files"]["note.txt"] == "+++ /dev/null\n"


@pytest.mark.parametrize(
    "bad", ["../outside", "/tmp/outside", "..\\outside", "C:/outside", ".git/config"]
)
def test_path_scope(work, bad):
    root, call = work
    with pytest.raises(ToolError):
        call("apply_patch", diff=DIFF, paths=["note.txt", bad])
    assert (root / "note.txt").read_text() == "old\n"


@pytest.mark.parametrize(
    "bad",
    [
        "--- a/../outside\n+++ b/note.txt",
        "--- a/note.txt\n+++ b/other.txt",
        "diff --git a/other b/note.txt\n--- a/note.txt\n+++ b/note.txt",
        "diff --git a/note.txt b/note.txt\nnew file mode 120000\n--- /dev/null\n+++ b/note.txt",
    ],
)
def test_conflicting_diff_headers(work, bad):
    root, call = work
    with pytest.raises(ToolError):
        call("apply_patch", diff=bad + "\n@@ -1 +1 @@\n-old\n+new\n", paths=["note.txt"])
    assert (root / "note.txt").read_text() == "old\n"


def test_symlinks_and_hardlinks(work, tmp_path):
    root, call = work
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "value").write_text("old\n")
    (root / "dir").symlink_to(outside, target_is_directory=True)
    (root / "link").symlink_to(outside / "value")
    (root / "missing").symlink_to(outside / "absent")
    os.link(outside / "value", root / "hardlink")
    for target in ["dir/value", "dir/absent", "link", "missing", "hardlink"]:
        with pytest.raises(ToolError):
            call("apply_patch", diff=DIFF, paths=["note.txt", target])
    assert (root / "note.txt").read_text() == "old\n"
    assert (outside / "value").read_text() == "old\n"


@pytest.mark.parametrize("extra", [{}, {"files": {}, "paths": []}, {"paths": []}])
def test_requires_one_explicit_scope(work, extra):
    _, call = work
    with pytest.raises(ToolError):
        call("apply_patch", diff=DIFF, **extra)


def test_deterministic_fuzzy_and_model_gate(work, monkeypatch):
    _, call = work
    diff = DIFF.replace("@@ -1 +1 @@", "@@ -1,2 +1,2 @@\n stale context")
    assert call("apply_patch", diff=diff, files={"note.txt": "real context\nold\n"})["files"] == {
        "note.txt": "real context\nnew\n"
    }
    monkeypatch.setattr(patches, "apply_patch_to_content", lambda *a: None)
    monkeypatch.setattr(patches, "adapted", lambda *a: None)
    with pytest.raises(ToolError, match="PATCHLING_LLM_API_KEY"):
        call("apply_patch", diff=diff, files={"note.txt": "real context\nold\n"})
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "fixture")
    monkeypatch.setattr(
        patches.core,
        "call_llm_for_apply_with_think_tool_available",
        lambda *a, **kw: "real context\nnew\n",
    )
    assert (
        call("apply_patch", diff=diff, files={"note.txt": "real context\nold\n"})["files"][
            "note.txt"
        ]
        == "real context\nnew\n"
    )


def test_generated_patch_has_same_scope_and_stale_write_guard(work, monkeypatch):
    root, call = work
    other = root / "other"
    other.write_text("private\n")
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "fixture")

    def generate(env, goal, **options):
        assert "private" not in env
        return DIFF + DIFF.replace("note.txt", "other")

    monkeypatch.setattr(server.patchling, "generate_diff", generate)
    with pytest.raises(ToolError, match="Unselected"):
        call("generate_and_apply", goal="rename old", paths=["note.txt"])
    assert (root / "note.txt").read_text() == "old\n"

    def concurrent_edit(*args, **options):
        (root / "note.txt").write_text("editor change\n")
        return DIFF

    monkeypatch.setattr(server.patchling, "generate_diff", concurrent_edit)
    with pytest.raises(ToolError, match="changed"):
        call("generate_and_apply", goal="rename old", paths=["note.txt"])
    assert (root / "note.txt").read_text() == "editor change\n"
    assert other.read_text() == "private\n"


def test_relevance_provider_errors_fail_closed(work, monkeypatch):
    _, call = work
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "fixture")
    monkeypatch.setattr(
        server.patchling,
        "filter_relevant",
        lambda *a, **k: SimpleNamespace(errors=["bad classification"]),
    )
    with pytest.raises(ToolError, match="classification failed"):
        call("filter_relevant", goal="a goal", paths=["note.txt"])


@pytest.mark.parametrize("tool", ["generate_and_apply", "filter_relevant"])
def test_blank_key_never_dispatches_a_request(work, monkeypatch, tool):
    root, call = work
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "  ")

    def unexpected_request(*args, **kwargs):
        pytest.fail("A blank key should stop before a request")

    monkeypatch.setattr(server.patchling, "generate_diff", unexpected_request)
    monkeypatch.setattr(server.patchling, "filter_relevant", unexpected_request)
    with pytest.raises(ToolError, match="PATCHLING_LLM_API_KEY"):
        call(tool, goal="edit", paths=["note.txt"])
    assert (root / "note.txt").read_text() == "old\n"


@pytest.mark.parametrize("status, hint", [(401, "access"), (402, "balance"), (403, "access")])
def test_rejection_gives_a_recovery_step_and_keeps_current_files(work, monkeypatch, status, hint):
    root, call = work
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", " fixture ")

    def reject(*args, **kwargs):
        assert kwargs["api_key"] == "fixture"
        error = RuntimeError("private provider response")
        error.response = SimpleNamespace(status_code=status)
        raise error

    monkeypatch.setattr(server.patchling, "generate_diff", reject)
    monkeypatch.setattr(
        server.patchling,
        "filter_relevant",
        lambda *a, **kw: SimpleNamespace(errors=["private provider response"], rejected_status=status),
    )
    for name in ("filter_relevant", "generate_and_apply"):
        with pytest.raises(ToolError, match=rf"HTTP {status}.*{hint}") as failure:
            call(name, goal="edit", paths=["note.txt"])
        assert "private" not in str(failure.value)
        assert (root / "note.txt").read_text() == "old\n"


def test_missing_or_interrupted_output_never_commits_and_can_be_retried(work, monkeypatch):
    root, call = work
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "fixture")
    outcomes = iter(["", server.patchling.IncompleteCompletionError("private text"), DIFF])

    def generate(*args, **kwargs):
        result = next(outcomes)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(server.patchling, "generate_diff", generate)
    for hint in ("model returned no file patch", "reply was incomplete"):
        with pytest.raises(ToolError, match=hint) as failure:
            call("generate_and_apply", goal="edit", paths=["note.txt"])
        assert "private" not in str(failure.value)
        assert (root / "note.txt").read_text() == "old\n"
    assert call("generate_and_apply", goal="edit", paths=["note.txt"])["changed"] == ["note.txt"]
    assert (root / "note.txt").read_text() == "new\n"


def test_restore_after_write_failure(work, monkeypatch):
    root, call = work
    (root / "other").write_text("old\n")
    install = workspace.install

    def fail_second(fd, name, tmp, **kwargs):
        if name == "other":
            raise OSError("simulated commit failure")
        install(fd, name, tmp, **kwargs)

    monkeypatch.setattr(workspace, "install", fail_second)
    with pytest.raises(ToolError, match="simulated commit failure"):
        call(
            "apply_patch",
            diff=DIFF + DIFF.replace("note.txt", "other"),
            paths=["note.txt", "other"],
        )
    assert {p.name: p.read_text() for p in root.iterdir()} == {
        "other": "old\n",
        "note.txt": "old\n",
    }


def test_root_required_and_absolute():
    import shutil

    command = shutil.which("patchling-mcp") or str(
        Path(os.sys.executable).with_name("patchling-mcp")
    )
    for args in ([], ["--root", "."]):
        p = subprocess.run([command, *args], check=False, input="", capture_output=True, text=True)
        assert p.returncode != 0 and "--root" in p.stderr


def test_refuses_symlinked_root(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    with pytest.raises(OSError):
        workspace.open_root(link)


def test_model_cannot_empty_file_containing_literal_marker(work, monkeypatch):
    root, call = work
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "fixture")
    monkeypatch.setattr(patches, "apply_patch_to_content", lambda *args: None)
    monkeypatch.setattr(patches, "adapted", lambda *args: None)
    monkeypatch.setattr(
        patches.core, "call_llm_for_apply_with_think_tool_available", lambda *a, **kw: ""
    )
    diff = DIFF.replace("-old\n+new", "-missing\n++++ /dev/null")
    with pytest.raises(ToolError, match="did not preserve"):
        call("apply_patch", diff=diff, paths=["note.txt"])
    assert (root / "note.txt").read_bytes() == b"old\n"


def test_header_shaped_lines_inside_a_counted_hunk(work):
    _, call = work
    diff = ("--- a/note.txt\n+++ b/note.txt\n@@ -1 +1 @@\n--- old operand\n+++ new operand\n"
            "--- a/list\n+++ b/list\n@@ -1 +1 @@\n-one\n+two\n")
    result = call("apply_patch", diff=diff, files={"note.txt": "-- old operand\n", "list": "one\n"})
    assert result["files"] == {"note.txt": "++ new operand\n", "list": "two\n"}


@pytest.mark.parametrize(("original", "body", "expected"), [
    # Every line of the file ends the same way, so the endings of the rows say nothing.
    ("old\r\n", "-old\r\n+new\n", "new\r\n"),
    ("old\n", "-old\n+new\r\n", "new\n"),
    ("old\r\n", "-old\n+new\n", "new\r\n"),
    # In a file with mixed endings they are data.
    ("old\r\nend\n", "-old\r\n+new\n", "new\nend\n"),
    ("old\nend\r\n", "-old\n+new\r\n", "new\r\nend\r\n"),
    # So are they in a row that changes nothing else.
    ("old\n", "-old\n+old\r\n", "old\r\n"),
])
def test_explicit_and_inherited_line_endings(work, original, body, expected):
    root, call = work
    name = "note.txt"
    diff = f"--- a/{name}\n+++ b/{name}\n@@ -1 +1 @@\n{body}"
    assert call("apply_patch", diff=diff, files={name: original})["files"][name] == expected
    (root / name).write_bytes(original.encode())
    call("apply_patch", diff=diff, paths=[name])
    assert (root / name).read_bytes() == expected.encode()


@pytest.mark.parametrize("tool", ["generate_and_apply", "filter_relevant"])
def test_blank_goal_stops_before_provider_or_workspace_changes(work, tool):
    root, call = work
    with pytest.raises(ToolError, match="non-empty goal"):
        call(tool, goal=" \t", paths=["note.txt"])
    assert (root / "note.txt").read_text() == "old\n"


def test_model_preserves_leading_spaces_and_final_newline(work, monkeypatch):
    _, call = work
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "fixture")
    monkeypatch.setattr(patches, "apply_patch_to_content", lambda *a: None)
    monkeypatch.setattr(patches, "adapted", lambda *a: None)
    monkeypatch.setattr(patches.core, "call_llm_for_apply", lambda *a, **kw: "    new\n")
    diff = DIFF.replace("-old", "-    old").replace("+new", "+    new")
    # Route the response through the real reasoning and whitespace cleanup.
    result = call("apply_patch", diff=diff, files={"note.txt": "    old\n"})
    assert result["files"] == {"note.txt": "    new\n"}


MISMATCH = "--- a/note.txt\n+++ b/note.txt\n@@ -1,2 +1,2 @@\n one\n-zzz\n+TWO\n"


def test_missing_key_reports_the_mismatch_first(work):
    _, call = work
    with pytest.raises(ToolError) as refused:
        call("apply_patch", diff=MISMATCH, files={"note.txt": "one\ntwo\nthree\n"})
    message = str(refused.value)
    assert "'note.txt' (no_match: deletion_mismatch at source line 2)" in message
    assert message.index("deletion_mismatch") < message.index("PATCHLING_LLM_API_KEY")


@pytest.mark.parametrize("text, diff, error", [
    ("one\ntwo\nthree\n", MISMATCH,
     {"code": "no_match", "path": "note.txt", "reason": "deletion_mismatch", "source_line": 2}),
    ("old\nold\n", DIFF.replace("@@ -1 +1 @@", "@@"),
     {"code": "ambiguous", "path": "note.txt", "reason": "ambiguous_match", "source_line": None}),
])
def test_local_only_never_reaches_the_provider(work, monkeypatch, text, diff, error):
    root, call = work
    (root / "note.txt").write_text(text)
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "fixture")

    def unexpected_request(*args, **kwargs):
        raise AssertionError("requested a model")

    monkeypatch.setattr(patches.core, "call_llm_for_apply_with_think_tool_available", unexpected_request)
    for scope in ({"files": {"note.txt": text}}, {"paths": ["note.txt"]}):
        assert call("apply_patch", diff=diff, local_only=True, **scope) == {"changed": [], "error": error}
    assert (root / "note.txt").read_text() == text


@pytest.mark.parametrize("diff, expected", [
    (DIFF + "@@\n-c\n+C\n", "new\nb\nC\n"),
    (DIFF + "@@\n-missing\n+C\n", {"code": "no_match", "path": "note.txt", "reason": "no_anchor", "source_line": None}),
    (DIFF.replace("@@ -1 +1 @@\n-old", "@@ -99,0 +99 @@"),
     {"code": "invalid_patch", "path": "note.txt", "reason": None, "source_line": None}),
])
def test_git_never_drops_or_moves_a_hunk(work, diff, expected):
    _, call = work
    files = {"note.txt": "old\nb\nc\n"}
    result = call("apply_patch", diff=diff, files=files, local_only=True)
    if isinstance(expected, dict):
        assert result == {"changed": [], "error": expected}
    else:
        assert result["files"] == {"note.txt": expected}


def test_repeated_patch_changes_nothing(work):
    _, call = work
    diff = DIFF.replace("@@ -1 +1 @@\n-old\n+new\n", "@@ -1,3 +1,3 @@\n a\n-old\n+new\n c\n")
    files = {"note.txt": "a\nnew\nc\n"}
    assert call("apply_patch", diff=diff, files=files, local_only=True) == {
        "changed": [], "methods": {"note.txt": "satisfied"}, "files": files}


@pytest.mark.parametrize("hunk, text, method, expected", [
    ("@@ -9,3 +9,3 @@\n a\n-old\n+new\n c\n", "a\nold\nc\n", "exact", "a\nnew\nc\n"),
    ("@@ -1,3 +1,3 @@\n x\n-old\n+new\n y\n", "a\nold\nc\n", "adapted", "a\nnew\nc\n"),
    ("@@ -1,3 +1,3 @@\n a\n-old\n+new\n c\n@@ -4 +4 @@\n-d\n+D\n", "a\nnew\nc\nd\n", "anchored", "a\nnew\nc\nD\n"),
])
def test_result_names_the_match_method(work, hunk, text, method, expected):
    _, call = work
    diff = DIFF[:DIFF.index("@@")] + hunk
    assert call("apply_patch", diff=diff, files={"note.txt": text}, local_only=True) == {
        "changed": ["note.txt"], "methods": {"note.txt": method}, "files": {"note.txt": expected}}


@pytest.mark.parametrize("text, diff, expected", [
    ("a\nold\nz\n", DIFF, "a\nnew\nz\n"),
    ("old\nq\nold\n", DIFF.replace("-1 +1", "-3 +3"), "old\nq\nnew\n"),
    ("real context\nold\n", DIFF.replace("@@ -1 +1 @@", "@@ -1,2 +1,2 @@\n stale context"), "real context\nnew\n"),
])
def test_local_only_keeps_every_local_matcher(work, text, diff, expected):
    _, call = work
    assert call("apply_patch", diff=diff, files={"note.txt": text}, local_only=True)["files"] == {"note.txt": expected}


@pytest.mark.parametrize("hunk, text, method, expected", [
    # Git joins these rows if the file lacks a final line break.
    ("@@ -1,0 +2 @@\n+[prod]\n", "port = 2", "line_number", "port = 2\n[prod]\n"),
    ("@@ -1,0 +2 @@\n+[prod]\n\\ No newline at end of file\n", "port = 2", "line_number", "port = 2\n[prod]"),
    ("@@ -1 +1,2 @@\n port = 2\n+[prod]\n", "port = 2", "exact", "port = 2\n[prod]\n"),
    ("@@ -1,0 +2 @@\n+b\n@@ -2 +3 @@\n-c\n+C\n", "a\nc\n", "line_number", "a\nb\nC\n"),
    ("@@ -0,0 +1 @@\n+a\n", "", "exact", "a\n"),
])
def test_an_insertion_never_joins_a_line(work, hunk, text, method, expected):
    _, call = work
    diff = DIFF[:DIFF.index("@@")] + hunk
    assert call("apply_patch", diff=diff, files={"note.txt": text}, local_only=True) == {
        "changed": ["note.txt"], "methods": {"note.txt": method}, "files": {"note.txt": expected}}


@pytest.mark.parametrize("hunk, text", [
    ("@@ -3 +3 @@\n-old\n+new\n", "old\nq\nz\nold\n"),
    ("@@ -1 +1,2 @@\n old\n+new\n", "old\nnew\nz\n"),
    ("@@ -3 +3,2 @@\n+new\n z\n", "old\nnew\nz\n"),
    # Blank rows let the same hunk fit once more above the rows that it has added.
    ("@@ -1,6 +1,9 @@\n # log\n \n+## 2\n+- b\n+\n ## 1\n - a\n \n end\n", "# log\n\n## 2\n- b\n\n## 1\n- a2\n\nend\n"),
])
def test_refuses_copies_and_repeated_insertions(work, monkeypatch, hunk, text):
    _, call = work
    requests = []
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "fixture")
    monkeypatch.setattr(patches.core, "call_llm_for_apply_with_think_tool_available", requests.append)
    diff = DIFF[:DIFF.index("@@")] + hunk
    error = {"code": "ambiguous", "path": "note.txt", "reason": "ambiguous_match", "source_line": None}
    assert call("apply_patch", diff=diff, files={"note.txt": text}, local_only=True) == {"changed": [], "error": error}
    if "old\nq" not in text:  # A model can find the right copy, but cannot tell whether an insertion is wanted twice.
        assert call("apply_patch", diff=diff, files={"note.txt": text}) == {"changed": [], "error": error}
    assert not requests


@pytest.mark.parametrize("hunk, files", [
    ("--- /dev/null\n+++ b/f\n@@ -0,0 +1 @@\n+a\n-b\n", {"f": None}),
    ("--- a/f\n+++ /dev/null\n@@ -1 +0,0 @@\n-a\n", {"f": "a\nb\n"}),
    ("--- a/f\n+++ /dev/null\n@@ -1 +0,0 @@\n-a\n\\ No newline at end of file\n", {"f": "a\n"}),
])
def test_creation_and_deletion_must_match_completely(work, hunk, files):
    _, call = work
    with pytest.raises(ToolError, match="Creation or deletion hunk does not match"):
        call("apply_patch", diff=hunk, files=files)


GIT_INDEX = "diff --git a/note.txt b/note.txt\nindex 7898192..1f9e3b5 100644\n"


@pytest.mark.parametrize("diff, fits", [
    (GIT_INDEX + DIFF.replace("+new", "++ new"), True),
    # Without that proof of Git, the second marker can be a mistake. So can it with wrong counts.
    (DIFF.replace("+new", "++ new"), False),
    (GIT_INDEX + DIFF.replace("+new", "++ new").replace("+1 @@", "+1,2 @@"), False),
])
def test_reads_a_doubled_marker_as_git_wrote_it(work, diff, fits):
    _, call = work
    result = call("apply_patch", diff=diff, files={"note.txt": "old\n"}, local_only=True)
    assert result.get("files") == ({"note.txt": "+ new\n"} if fits else None)


CUT_OFF = "--- a/note.txt\n+++ b/note.txt\n@@ -1,4 +1,5 @@\n a\n-b\n+B\n"


@pytest.mark.parametrize("diff, outcome", [
    (CUT_OFF, {"code": "invalid_patch", "path": "note.txt", "reason": "malformed_hunk", "source_line": None}),
    # An end that is there makes the same counts a mere mistake.
    (f"```diff\n{CUT_OFF}```\n", {"note.txt": "exact"}),
    (CUT_OFF + "\n--- a/z\n+++ b/z\n@@ -1 +1 @@\n-z\n+Z\n", {"note.txt": "exact", "z": "exact"}),
])
def test_refuses_a_diff_that_stops_in_a_hunk(work, diff, outcome):
    _, call = work
    result = call("apply_patch", diff=diff, files={"note.txt": "a\nb\nc\nd\n", "z": "z\n"}, local_only=True)
    if "code" in outcome:
        assert result == {"changed": [], "error": outcome}
    else:
        assert result["methods"] == outcome
        assert result["files"]["note.txt"] == "a\nB\nc\nd\n"
