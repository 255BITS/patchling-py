"""Rules that go beyond the portable contract: smartapply, disk writes and argument types."""

import asyncio
import json
import os
import time
from pathlib import Path

import pytest

import patchling
from patchling import (
    PatchError,
    SmartApplyError,
    apply_anchored,
    apply_diff,
    asmartapply,
    parse_diff_per_file,
    plan_anchored,
    save_files,
    smartapply,
    smartapply_detailed,
)
from patchling import core, gptpatch
from patchling.applydiff import UnsafePathError, apply_changes_only, apply_patch_to_content


@pytest.fixture(autouse=True)
def no_model(monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError("requested a model")

    monkeypatch.setattr(core, "call_llm_for_apply_with_think_tool_available", unexpected)
    monkeypatch.setattr(core, "AsyncOpenAI", unexpected)


def edit(path, body="@@ -1 +1 @@\n-a\n+b\n"):
    return f"--- a/{path}\n+++ b/{path}\n{body}"


def envelope(body, path="f"):
    return f"*** Begin Patch\n*** Update File: {path}\n{body}*** End Patch\n"


def refusal(diff, files, **options):
    with pytest.raises(SmartApplyError) as refused:
        smartapply(diff, files, **options)
    return refused.value.code, refused.value.path


# Paths (S2 and S3)

@pytest.mark.parametrize("path", ["/etc/x", "C:x", "\\x", "../x", "d\\..\\x", "d//x", "./x", "d/./x", "a\x07b"])
def test_smartapply_refuses_unsafe_paths_except_known_keys(path):
    diff = f"--- /dev/null\n+++ {path}\n@@ -0,0 +1 @@\n+k\n"
    assert refusal(diff, {}) == ("unsafe_path", path)
    with pytest.raises(SmartApplyError) as refused:
        asyncio.run(asmartapply(diff, {}))
    assert refused.value.code == "unsafe_path"
    changed = f"--- {path}\n+++ {path}\n@@ -1 +1 @@\n-a\n+b\n"
    assert smartapply(changed, {path: "a\n"}) == {path: "b\n"}


def test_smartapply_refuses_unsafe_edit_blocks():
    diff = "../f.js\n<<<<<<< SEARCH\n=======\nx\n>>>>>>> REPLACE\n"
    assert refusal(diff, {}) == ("unsafe_path", "../f.js")
    assert parse_diff_per_file(diff) == []


@pytest.mark.parametrize("path", [".git/config", "d/.GIT/config", ".git. /config", "GIT~1/config", "d\\.git\\config"])
def test_git_directory_is_never_a_target(path, tmp_path):
    for anchored in (False, True):
        assert refusal(edit(path), {path: "a\n"}, anchored_context=anchored) == ("unsafe_path", path)
    with pytest.raises(PatchError) as refused:
        apply_anchored(edit(path), {path: "a\n"})
    assert refused.value.code == "unsafe_path"
    assert apply_diff(tmp_path, f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +1 @@\n+k\n") is False
    with pytest.raises(UnsafePathError):
        save_files({path: "k\n"}, tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_git_directory_behind_a_link(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("a\n")
    (tmp_path / "g").symlink_to(".git")
    assert apply_diff(tmp_path, edit("g/config")) is False
    with pytest.raises(UnsafePathError):
        save_files({"g/config": "b\n"}, tmp_path)
    assert (tmp_path / ".git" / "config").read_text() == "a\n"


def test_git_related_names_are_allowed(tmp_path):
    names = [".github/x.yml", ".gitignore", ".gitattributes", "a.git/x"]
    files = dict.fromkeys(names, "a\n")
    diff = "".join(map(edit, names))
    assert smartapply(diff, files) == apply_anchored(diff, files) == dict.fromkeys(names, "b\n")
    save_files(files, tmp_path)
    assert apply_diff(tmp_path, diff) is True


# smartapply refusals and matching

def test_smartapply_error_code_and_detailed_result():
    diff = "--- /dev/null\n+++ b/g\n@@ -0,0 +1 @@\n+new\n" + edit("f")
    files = {"f": "a\n", "g": "mine\n"}
    assert refusal(diff, files) == ("already_exists", "g")
    result = smartapply_detailed(diff, files)
    assert [(r.path, r.status, r.code) for r in result.results] == [("g", "failed", "already_exists"),
                                                                      ("f", "clean", None)]
    assert result.files == {"f": "b\n", "g": "mine\n"}


@pytest.mark.parametrize("files, code", [
    ({}, "missing_file"), ({"f": "x\n"}, "no_match"), ({"f": "a\na\n"}, "ambiguous"),
])
def test_smartapply_edit_block_codes(files, code):
    assert refusal("f\n<<<<<<< SEARCH\na\n=======\nb\n>>>>>>> REPLACE\n", files) == (code, "f")


def test_model_failure_has_no_code(monkeypatch):
    monkeypatch.setattr(core, "call_llm_for_apply_with_think_tool_available", lambda *args, **kwargs: "unrelated\n")
    files = {"f": "one\ntwo\nthree\n"}
    diff = edit("f", "@@ -1,2 +1,2 @@\n one\n-zzz\n+TWO\n")
    assert refusal(diff, files, api_key="x") == (None, None)
    assert smartapply_detailed(diff, files, api_key="x").results[0].code is None


def test_anchored_smartapply_prefers_the_complete_plan():
    files = {"f": "[a]\nx = 1\n[b]\nx = 1\n"}
    # Line 1 is no copy. A marker on an added row cannot settle that, since nothing confirms it.
    diff = edit("f", "@@ -1 +1 @@\n-x = 1\n+x = 2\n\\ No newline at end of file\n")
    assert refusal(diff, files, anchored_context=True) == ("ambiguous", "f")
    assert apply_anchored(diff, files) == {"f": "[a]\nx = 1\n[b]\nx = 2"}
    # A marker on the last old row fits only a file without a final line break.
    diff = edit("f", "@@ -1 +1 @@\n-x = 1\n\\ No newline at end of file\n+x = 2\n")
    result = smartapply_detailed(diff, {"f": files["f"][:-1]}, anchored_context=True)
    assert result.files == {"f": "[a]\nx = 1\n[b]\nx = 2\n"}
    assert result.results[0].status == "clean"
    gap = smartapply_detailed(edit("f", "@@ -1,4 +1,4 @@\n one\n two\n three\n-a\n+b\n four\n"),
                              {"f": "one\ntwo\n// A note.\nthree\na\nfour\n"}, anchored_context=True)
    assert gap.files == {"f": "one\ntwo\n// A note.\nthree\nb\nfour\n"}
    assert gap.results[0].status == "adapted"
    exact = smartapply_detailed(edit("f"), {"f": "a\n"}, anchored_context=True)
    assert (exact.files, exact.results[0].status) == ({"f": "b\n"}, "clean")
    assert refusal(edit("f", "@@\n-x = 1\n+y\n"), files, anchored_context=True) == ("ambiguous", "f")


EOF = "\\ No newline at end of file\n"


@pytest.mark.parametrize("source, old, new", [
    ("[a]\nx\n[b]\nx", EOF, ""), ("[a]\nx\n[b]\nx", "", EOF), ("[a]\nx\n[b]\nx", EOF, EOF), ("[a]\nx\n[b]\nx\n", "", EOF),
], ids=["old", "new", "both", "terminated"])
def test_no_end_marker_outweighs_a_line_number_that_names_a_copy(source, old, new, tmp_path, monkeypatch):
    def at(line):
        return edit("f", f"@@ -{line} +{line} @@\n-x\n{old}+y\n{new}")

    def command(line, *flags):
        (tmp_path / "f").write_bytes(source.encode())
        proposal = tmp_path / "f.patch"
        proposal.write_bytes(at(line).encode())
        monkeypatch.setattr("sys.argv", ["patchling-apply", str(proposal), "--project-dir", str(tmp_path),
                                         "--local-only", "--smart-match", *flags])
        return gptpatch.main(), (tmp_path / "f").read_bytes().decode()

    files, expected = {"f": source}, "[a]\nx\n[b]\ny" + ("" if new else "\n")
    with pytest.raises(AssertionError, match="requested a model"):
        smartapply(at(2), files)
    for apply in (smartapply, lambda *args, **kwargs: asyncio.run(asmartapply(*args, **kwargs))):
        with pytest.raises(SmartApplyError) as refused:
            apply(at(2), files, anchored_context=True)
        assert (refused.value.code, refused.value.path) == ("ambiguous", "f")
    assert command(2) == command(2, "--anchored-context") == (1, source)
    # The portable functions decide by the marker.
    assert apply_anchored(at(2), files) == {"f": expected}
    for options in ({}, {"anchored_context": True}):
        result = smartapply_detailed(at(4), files, **options)
        assert (result.files, result.results[0].status) == ({"f": expected}, "clean")
    assert command(4) == command(4, "--anchored-context") == (0, expected)


REFUSED_REPLIES = {
    "command fence": f"```diff\n{edit('f')}```\n\nRun:\n```bash\npython f\n```\n",
    "raw and fenced patch": f"{edit('f')}\nand\n```diff\n{edit('g')}```\n",
    "raw patch and SEARCH block": edit("f") + "g\n<<<<<<< SEARCH\na\n=======\nb\n>>>>>>> REPLACE\n",
}


@pytest.mark.parametrize("diff", REFUSED_REPLIES.values(), ids=REFUSED_REPLIES)
def test_anchored_smartapply_never_ignores_a_refused_reply(diff):
    files = {"f": "a\n", "g": "a\n"}
    for apply in (smartapply, smartapply_detailed):
        with pytest.raises(SmartApplyError) as refused:
            apply(diff, files, anchored_context=True)
        assert refused.value.code == "invalid_patch"
    with pytest.raises(SmartApplyError):
        asyncio.run(asmartapply(diff, files, anchored_context=True))
    assert smartapply("There is nothing to change.", files, anchored_context=True) == files


def test_smartapply_never_drops_an_edit_after_a_raw_patch():
    assert refusal(REFUSED_REPLIES["raw patch and SEARCH block"], {"f": "a\n", "g": "a\n"})[0] == "invalid_patch"


def test_anchored_smartapply_creates_a_file_from_additions():
    create = edit("n", "@@ -0,0 +1 @@\n+a\n")
    assert smartapply(create, {}, anchored_context=True) == smartapply(create, {}) == {"n": "a\n"}
    with pytest.raises(SmartApplyError, match="Missing file"):
        smartapply(edit("n"), {}, anchored_context=True)


@pytest.mark.parametrize("bad, code", [
    (edit(".git/x"), "unsafe_path"), (edit("../x"), "unsafe_path"), (edit("g", "@@ -1 +1 @@\n a\n"), "invalid_patch"),
    ("--- a/g\n+++ a/g\n@@ -1 +1 @@\n-a\n+b\n", "ambiguous"),
])
def test_anchored_detailed_result_reports_each_file(bad, code):
    files = {"f": "a\n", "g": "a\n", "a/g": "a\n"}
    result = smartapply_detailed(edit("f") + bad, files, anchored_context=True)
    assert result.files == {**files, "f": "b\n"}
    assert [(r.status, r.code) for r in result.results] == [("clean", None), ("failed", code)]


def test_label_below_the_only_site_is_never_ignored():
    files = {"f": "class A:\n    x = 1\nclass B:\n    y = 3\n"}
    diff = envelope("@@ class B:\n-    x = 1\n+    x = 2\n")
    assert refusal(diff, files, anchored_context=True) == ("no_match", "f")
    assert plan_anchored(diff, files).hunks[0]["reason"] == "label_mismatch"
    for apply in (apply_changes_only, apply_patch_to_content):
        assert apply(files["f"], "@@ @@ class B:\n-    x = 1\n+    x = 2\n") is None


def test_repeated_labelled_patch_never_edits_the_next_block():
    hunk = "@@ {}class A:\n-  x = 1\n+  x = 2\n"
    diff = envelope(hunk.format(""))
    once = apply_anchored(diff, {"f": "class A:\n  x = 1\nclass B:\n  x = 1\n"})
    assert once == {"f": "class A:\n  x = 2\nclass B:\n  x = 1\n"}
    assert refusal(diff, once, anchored_context=True) == ("no_match", "f")
    assert plan_anchored(diff, once).hunks[0]["reason"] == "label_mismatch"
    for apply in (apply_changes_only, apply_patch_to_content):
        assert apply(once["f"], hunk.format("@@ ")) is None


def test_label_places_drifted_context_and_never_guesses():
    body = "def run(request):\n    x = 1\n"
    source = f"a = 0\n{body}b = 0\n{body}c = 0\n{body}"
    hunk = "@@ @@ {}\n def run(req):\n-    x = 1\n+    x = req\n"
    edited = f"a = 0\n{body}b = 0\n{body}c = 0\n{body.replace('1', 'request')}"
    assert smartapply(edit("f", hunk.format("c = 0")), {"f": source}) == {"f": edited}
    for label in ("b = 0", ""):
        assert apply_changes_only(source, hunk.format(label)) is None
    # The context is only found beside another copy than the labelled one.
    source = "A:\n  x = 1;\nB:\n  x = 1;\nmid = 0\nC:\n  x = 1;\n"
    assert apply_changes_only(source, "@@ @@ B:\n mid = 0\n gone\n-  x = 1\n+  x = 2\n") is None


CREATIONS = [case for case in json.loads((Path(__file__).parent / "fixtures/executor-contract.json").read_bytes())["cases"]
             if case["rule"] == "P14" and case["id"].startswith("creation-with") and "code" in case["anchored"]]


@pytest.mark.parametrize("case", CREATIONS, ids=lambda case: case["id"])
def test_new_file_whose_rows_all_lack_a_plus(case):
    for anchored in (False, True):
        assert refusal(case["diff"], case["original"], anchored_context=anchored) == ("invalid_patch", "n")


def test_bare_hunk_never_picks_one_of_several_copies():
    assert apply_patch_to_content("x\nx\n", edit("f", "@@\n-x\n+y\n")) is None
    # A line number still breaks a tie outside anchored mode.
    assert smartapply(edit("f", "@@ -3 +3 @@\n-x\n+y\n"), {"f": "x\nq\nx\n"}) == {"f": "x\nq\ny\n"}


def test_wrong_end_marker_needs_a_unique_match():
    marked = "@@ -1 +1 @@\n-x\n\\ No newline at end of file\n+y\n"
    assert apply_patch_to_content("x\nq\n", edit("f", marked)) == "y\nq\n"
    assert apply_patch_to_content("x\nq\nx\nq\n", edit("f", marked)) is None
    assert apply_patch_to_content("x\nq\nx", edit("f", marked)) == "x\nq\ny\n"


@pytest.mark.parametrize("body, before, after", [
    ("@@ class B:\n-x\n+y\n", "class A:\nx\nclass B:\nx\n", "class A:\nx\nclass B:\ny\n"),
    ("@@\n-x\n+y\n*** End of File\n", "x\nq\nx\n", "x\nq\ny\n"),
    ("@@\n+y\n*** End of File\n", "x", "x\ny\n"),
])
def test_placement_evidence_survives_the_public_split(body, before, after):
    (path, patch), = parse_diff_per_file(envelope(body))
    assert path == "f"
    assert apply_patch_to_content(before, patch) == after
    assert smartapply(patch if patch.startswith("---") else edit("f", patch), {"f": before}) == {"f": after}


def test_later_insertion_keeps_its_line_number():
    assert apply_patch_to_content("q\n", edit("f", "@@ -5,0 +6 @@\n+x\n")) is None
    assert apply_patch_to_content("q\n", edit("f", "@@ -2,0 +2 @@\n+x\n")) == "q\nx\n"


def test_overcounted_hunk_keeps_text_that_the_file_contains():
    body = "@@ -1,3 +1,1 @@\n k\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n"
    diff = "--- a/f\n+++ b/f\n" + body
    assert [path for path, _ in parse_diff_per_file(diff)] == ["f", "x"]
    # The first file holds the row, so it can only be a deletion there.
    with pytest.raises(PatchError) as refused:
        apply_anchored(diff, {"f": "k\n-- a/x\n", "x": "a\n"})
    assert refused.value.path == "f"


@pytest.mark.parametrize("info", ["", "patch"])
def test_unlabelled_patch_fences(info):
    # The missing row makes the counts wrong, so only the fence ends the hunk.
    diff = f"Here it is.\n\n```{info}\n{edit('f', '@@ -1,2 +1,2 @@{0}-a{0}+b{0}'.format(chr(10)))}```\n\nDone.\n"
    assert apply_anchored(diff, {"f": "a\n"}) == smartapply(diff, {"f": "a\n"}) == {"f": "b\n"}


def test_symlink_mode_after_the_file_header():
    diff = "--- /dev/null\n+++ b/l\nnew file mode 120000\n@@ -0,0 +1 @@\n+target\n"
    assert refusal(diff, {}) == ("invalid_patch", "l")


def test_mode_change_is_a_clean_no_op():
    diff = "diff --git a/f b/f\nold mode 100644\nnew mode 100755\n"
    for anchored in (False, True):
        result = smartapply_detailed(diff, {"f": "a\n"}, anchored_context=anchored)
        assert (result.files, result.results[0].status) == ({"f": "a\n"}, "clean")


# Plans

def test_plan_groups_hunks_and_reports_every_kind_of_candidate():
    diff = edit("f", "@@\n b\n+r\n r\n") + edit("g", "@@ -1 +1 @@\n-z\n+y\n") + edit("f", "@@ -1 +1 @@\n-z\n+c\n")
    plan = plan_anchored(diff, {"f": "b\nr\nr\nz\nb\nr\nr\n", "g": "x\n"})
    assert [(h["path"], h["section"], h["reason"]) for h in plan.hunks] == [
        ("f", 1, "ambiguous_match"), ("f", 2, "prior_section"), ("g", 1, "no_anchor")]
    assert plan.pending == ["f", "g"]
    assert [1, 2] in plan.hunks[0]["candidates"] and [1, 3] in plan.hunks[0]["candidates"]


def test_error_locates_the_first_unresolved_hunk():
    diff = edit("f", "@@ -1 +1 @@\n-a\n+b\n@@ -2 +2 @@\n-z\n+y\n")
    with pytest.raises(PatchError) as refused:
        apply_anchored(diff, {"f": "a\nq\n"})
    error = refused.value
    assert (error.code, error.path, error.reason, error.section, error.hunk) == (
        "no_match", "f", "no_anchor", 1, 2)


def test_lone_surrogate_in_anchored_text():
    assert apply_anchored(edit("f", "@@ -1 +1 @@\n-a\n+\ud83d\n"), {"f": "a\n"}) == {"f": "\ud83d\n"}


# Disk writes (R2 to R4)

def test_crlf_deletion_header_without_hunks(tmp_path):
    target = tmp_path / "f"
    target.write_bytes(b"a\r\n")
    assert apply_diff(tmp_path, "--- a/f\r\n+++ /dev/null\r\n") is True
    assert not target.exists()


def test_save_files_encodes_everything_before_writing(tmp_path):
    (tmp_path / "f").write_text("keep\n")
    with pytest.raises(ValueError):
        save_files({"new/n": "x\n", "f": "\ud83d"}, tmp_path)
    assert (tmp_path / "f").read_text() == "keep\n"
    assert not (tmp_path / "new").exists()


@pytest.mark.skipif(os.name == "nt" or not hasattr(os, "geteuid") or os.geteuid() == 0, reason="needs file modes")
def test_unwritable_target_stops_before_the_first_write(tmp_path):
    for name in ("f", "g"):
        (tmp_path / name).write_text("a\n")
    (tmp_path / "g").chmod(0o444)
    with pytest.raises(PermissionError):
        apply_diff(tmp_path, edit("f") + edit("g"))
    with pytest.raises(PermissionError):
        save_files({"f": "b\n", "g": "b\n"}, tmp_path)
    assert (tmp_path / "f").read_text() == "a\n"


@pytest.mark.parametrize("write", [
    lambda root: apply_diff(root, edit("f") + "--- a/old\n+++ /dev/null\n@@ -1 +0,0 @@\n-a\n"
                            "--- /dev/null\n+++ b/d/e/n\n@@ -0,0 +1 @@\n+n\n" + edit("last")),
    lambda root: save_files({"f": "b\n", "old": "b\n", "d/e/n": "n\n", "last": "b\n"}, root),
    lambda root: apply_diff(root, "".join(f"{name}\n<<<<<<< SEARCH\na\n=======\nb\n>>>>>>> REPLACE\n"
                                         for name in ("f", "old", "last"))),
])
def test_failed_write_restores_completed_files(tmp_path, monkeypatch, write):
    for name in ("f", "old", "last"):
        (tmp_path / name).write_text("a\n")
    (tmp_path / "old").chmod(0o640)
    original = Path.write_bytes

    def fail(self, data):
        if self.name == "last" and data != b"a\n":
            original(self, b"")
            raise OSError("disk full")
        return original(self, data)

    monkeypatch.setattr(Path, "write_bytes", fail)
    with pytest.raises(OSError, match="disk full"):
        write(tmp_path)
    assert {p.name: p.read_text() for p in tmp_path.iterdir()} == {"f": "a\n", "old": "a\n", "last": "a\n"}
    assert (tmp_path / "old").stat().st_mode & 0o777 == 0o640


def test_failed_restore_names_the_file(tmp_path, monkeypatch):
    (tmp_path / "f").write_text("a\n")

    def fail(self, data):
        raise OSError("disk full")

    monkeypatch.setattr(Path, "write_bytes", fail)
    with pytest.raises(OSError, match="disk full. Could not restore: .*f"):
        apply_diff(tmp_path, edit("f"))


# Argument types (R5)

def test_unrelated_contents_are_not_checked():
    files = {"f": "a\n", "image": b"\x89", "absent": None}
    for apply in (apply_anchored, smartapply):
        assert apply(edit("f"), files) == {**files, "f": "b\n"}


@pytest.mark.parametrize("call", [
    lambda: apply_anchored({}, "diff"),
    lambda: plan_anchored(None, {}),
    lambda: apply_anchored(edit("f"), {"f": b"bytes"}),
    lambda: smartapply(edit("f"), {"f": None}),
    lambda: smartapply({}, "diff"),
    lambda: smartapply_detailed("diff", [("f", "a")]),
    lambda: asyncio.run(asmartapply({}, "diff")),
    lambda: apply_diff("diff", {}),
    lambda: apply_diff({}, "diff"),
    lambda: save_files("directory", {}),
    lambda: save_files({"f": b"bytes"}, "directory"),
])
def test_wrong_argument_types(call):
    with pytest.raises(TypeError, match="expects"):
        call()


def test_error_types_are_public():
    assert issubclass(patchling.PatchError, ValueError)
    assert {"PatchError", "HunkDecision", "AnchoredPlan"} <= set(patchling.__all__)
    assert {"path", "status", "reason"} <= patchling.HunkDecision.__required_keys__
    assert "source_line" in patchling.HunkDecision.__optional_keys__


# Whole files beside a patch (G2) and repeated insertions (G3)

def whole(path):
    return f"{path}\n```\nnew\n```\n\n"


@pytest.mark.parametrize("diff", [
    f"```diff\n{edit('x')}```\n\n" + whole("y"),
    whole("y") + f"```diff\n{edit('x')}```\n",
    whole("app/my y.js") + whole("y"),
    edit("x") + whole("app/my y.js"),
])
def test_smartapply_never_drops_a_whole_file(diff):
    assert refusal(diff, {"x": "a\n"}) == ("invalid_patch", None)


def test_smartapply_ignores_an_example_beside_a_patch():
    diff = f"```diff\n{edit('x')}```\n\nThen run:\n```sh\nmake\n```\n"
    assert smartapply(diff, {"x": "a\n"}) == {"x": "b\n"}


def test_anchored_smartapply_never_repeats_an_insertion():
    diff, files = edit("x", "@@ -1 +1,2 @@\n a\n+b\n"), {"x": "a\nb\n"}
    assert refusal(diff, files, anchored_context=True) == ("ambiguous", "x")
    assert plan_anchored(diff, files).hunks[0]["candidates"] == [[1, 1], [1, 2]]


def test_smartapply_never_cuts_a_markdown_file_off_at_a_fence_of_its_own(tmp_path):
    diff = "README.md\n```\n# Demo\n\n```js\nrun();\n```\n\nThat is all.\n```\n"
    target = tmp_path / "README.md"
    target.write_text("# Old\n")
    assert refusal(diff, {"README.md": "# Old\n"}) == ("invalid_patch", None)
    assert not apply_diff(tmp_path, diff)
    assert target.read_text() == "# Old\n"


@pytest.mark.parametrize("body, path", [
    ("@@ -1 +1,2 @@\n a\n+b\n", "x"),
    ("@@ -1 +1 @@\n-gone\n+b\n", "y"),  # Needs a model, which the other refusal rules out.
])
def test_smartapply_reports_the_first_refusal_of_the_patch(monkeypatch, body, path):
    match = core._smart_match

    def slow_first(name, *args):
        if name == "x":
            time.sleep(.05)
        return match(name, *args)

    monkeypatch.setattr(core, "_smart_match", slow_first)
    diff = edit("x", body) + edit("y", "@@ -1 +1,2 @@\n a\n+b\n")
    assert refusal(diff, {"x": "a\nb\n", "y": "a\nb\n"}, anchored_context=True) == ("ambiguous", path)
