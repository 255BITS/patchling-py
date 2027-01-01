"""Whole-file changes must describe the current target before touching it."""

import asyncio
import sys
from types import SimpleNamespace

import pytest

from patchling import SmartApplyError, apply_diff, asmartapply, core, gptpatch, smartapply, smartapply_detailed
from patchling.applydiff import apply_patch_to_content, parse_diff_per_file


DELETE = "--- a/f\n+++ /dev/null\n@@ -1 +0,0 @@\n-old\n"
CREATE = "--- /dev/null\n+++ b/f\n@@ -0,0 +1 @@\n+new\n"
MODIFY = "--- a/f\n+++ b/f\n@@ -1 +1 @@\n-old\n+new\n"
GIT_DELETE = "diff --git a/f b/f\ndeleted file mode 100644\nindex 1234567..0000000\n"
ARGS = SimpleNamespace(beep=False, max_tokens=1000, model_first=True)


@pytest.fixture(autouse=True)
def no_provider(monkeypatch):
    def fail(*args, **kwargs):
        pytest.fail("File operation unexpectedly invoked a provider")

    monkeypatch.setattr(core, "_model_repair", fail)
    monkeypatch.setattr(core, "AsyncOpenAI", fail)


@pytest.mark.parametrize(("patch", "original"), [
    (DELETE, "recent\n"),
    (DELETE, "old\nkeep this too\n"),
    (DELETE, ""),
    (DELETE.replace("-old", '-print("old")'), "print('old')\n"),
    (GIT_DELETE, "recent\n"),
    (GIT_DELETE + DELETE, "old"),
    (GIT_DELETE + DELETE, "old\r\n"),
    (GIT_DELETE + DELETE, "old\r"),
    ("--- a/f\n+++ /dev/null\n-stray line", "old\n"),
    ("--- a/f\n+++ /dev/null\n++ /dev/null\n", "old\n"),
    (CREATE, "existing\n"),
    ("diff --git a/f b/f\nnew file mode 100644\n", "existing\n"),
])
def test_conflicts_never_reach_a_model_or_replace_content(tmp_path, patch, original):
    target = tmp_path / "f"
    target.write_bytes(original.encode())
    files = {"f": original}
    with pytest.raises(SmartApplyError, match="f:"):
        smartapply(patch, files)
    with pytest.raises(SmartApplyError, match="f:"):
        asyncio.run(asmartapply(patch, files))
    outcome = smartapply_detailed(patch, files)
    assert outcome.files == files
    assert [result.status for result in outcome.results] == ["failed"]
    assert apply_patch_to_content(original, patch) is None
    assert not apply_diff(tmp_path, patch)
    assert not core.smart_apply_patch(tmp_path, patch, "", ARGS).ok
    assert target.read_bytes() == original.encode()


def test_replaying_creation_is_a_noop_and_deletion_can_be_repeated(tmp_path):
    target = tmp_path / "f"
    target.write_bytes(b"new\n")
    result = smartapply_detailed(CREATE, {"f": "new\n"})
    assert result.files == {"f": "new\n"}
    assert result.results[0].status == "clean"
    assert not apply_diff(tmp_path, CREATE)
    assert core.smart_apply_patch(tmp_path, CREATE, "", ARGS).ok
    assert target.read_bytes() == b"new\n"
    assert smartapply(DELETE, {}) == {}
    assert asyncio.run(asmartapply(DELETE + DELETE, {"f": "old\n"})) == {}


def test_late_conflict_rolls_back_path_and_keeps_disk_unchanged(tmp_path):
    for name in ("f", "g"):
        (tmp_path / name).write_bytes(b"old\n")
    patch = MODIFY + MODIFY.replace("/f", "/g") + DELETE
    result = smartapply_detailed(patch, {"f": "old\n", "g": "old\n"})
    assert result.files == {"f": "old\n", "g": "new\n"}
    assert [item.status for item in result.results] == ["failed", "clean"]
    assert not apply_diff(tmp_path, patch)
    assert all(path.read_bytes() == b"old\n" for path in tmp_path.iterdir())


@pytest.mark.parametrize(("original", "body"), [
    ("old\n", DELETE),
    ("old\r\n", DELETE.replace("-old\n", "-old\r\n")),
    ("old", DELETE + "\\ No newline at end of file\n"),
    ("", ""),
])
def test_git_delete_matches_original_terminators(tmp_path, original, body):
    target = tmp_path / "f"
    target.write_bytes(original.encode())
    assert apply_diff(tmp_path, GIT_DELETE + body)
    assert not target.exists()
    assert smartapply(GIT_DELETE + body, {"f": original}) == {}


def test_cli_rechecks_disk_before_and_after_repair(tmp_path, monkeypatch):
    target = tmp_path / "f"
    target.write_text("user edit\n")
    result = core.smart_apply_patch(tmp_path, MODIFY, "", ARGS, original_files={"f": "old\n"})
    assert not result.ok and "changed" in result.failures["f"]

    def delayed_response(*args, **kwargs):
        target.write_text("user edit during repair\n")
        return "new\n"

    target.write_text("old\n")
    monkeypatch.setattr(core, "_model_repair", delayed_response)
    result = core.smart_apply_patch(tmp_path, MODIFY, "", ARGS)
    assert not result.ok and "changed" in result.failures["f"]
    assert target.read_text() == "user edit during repair\n"


@pytest.mark.parametrize(("before", "after"), [
    (b"old\nend\r\n", b"new\r\nend\r\n"),
    (b"old\nend\n", b"new\nend\n"),  # Every line of the file ends with LF.
])
def test_cli_patch_file_retains_literal_carriage_returns(tmp_path, monkeypatch, before, after):
    target = tmp_path / "f"
    target.write_bytes(before)
    patch_path = tmp_path / "change.diff"
    patch_path.write_bytes(MODIFY.replace("+new\n", "+new\r\n").encode())
    monkeypatch.setattr(sys, "argv", ["patchling-apply", str(patch_path), "--project-dir", str(tmp_path),
                                      "--dumb", "--nobeep"])
    assert gptpatch.main() == 0
    assert target.read_bytes() == after


@pytest.mark.parametrize("prefixes", ["ab", "ba", "iw", "wi", "ci", "ic", "cw", "wc", "12", "21"])
def test_quoted_git_names_and_mnemonic_prefixes(tmp_path, prefixes):
    name = 'café "été".txt'
    quoted = r'caf\303\251 \"\303\251t\303\251\".txt'
    old, new = (f'"{p}/{quoted}"' for p in prefixes)
    patch = f"diff --git {old} {new}\n--- {old}\n+++ {new}\n@@ -1 +1 @@\n-old\n+new\n"
    target = tmp_path / name
    target.write_bytes(b"old\n")
    assert parse_diff_per_file(patch) == [(name, patch.rstrip())]
    assert smartapply(patch, {name: "old\n"}) == {name: "new\n"}
    assert apply_diff(tmp_path, patch)
    assert target.read_bytes() == b"new\n"


def test_spaces_survive_multi_file_git_preambles_and_timestamps(tmp_path):
    name = "one b/file name "
    diff = (MODIFY + f"diff --git a/{name} b/{name}\n--- /dev/null\n+++ b/{name}\t\n"
            "@@ -0,0 +1 @@\n+created\n")
    (tmp_path / "f").write_text("old\n")
    assert apply_diff(tmp_path, diff)
    assert (tmp_path / name).read_text() == "created\n"
    assert smartapply(diff, {"f": "old\n"}) == {"f": "new\n", name: "created\n"}


@pytest.mark.parametrize("directory", ["a", "b", "c"])
def test_no_prefix_does_not_retarget_a_sibling(directory):
    path = f"{directory}/f"
    patch = f"diff --git {path} {path}\n--- {path}\n+++ {path}\n@@ -1 +1 @@\n-old\n+new\n"
    assert smartapply(patch, {path: "old\n", "f": "old\n"}) == {path: "new\n", "f": "old\n"}


def test_indexed_insertion_keeps_lf_and_literal_plus(tmp_path):
    patch = ("diff --git a/f b/f\nindex 1234567..abcdef1 100644\n"
             "--- a/f\n+++ b/f\n@@ -1,0 +2 @@\n++literal\n")
    before = "one\r\ntwo\r\n"
    expected = "one\r\n+literal\ntwo\r\n"
    (tmp_path / "f").write_bytes(before.encode())
    assert apply_diff(tmp_path, patch)
    assert (tmp_path / "f").read_bytes() == expected.encode()
    assert smartapply(patch, {"f": before}) == {"f": expected}
    assert asyncio.run(asmartapply(patch, {"f": before})) == {"f": expected}


def test_add_file_can_include_literal_plus():
    diff = "*** Begin Patch\n*** Add File: f\n++literal\n*** End Patch"
    assert smartapply(diff, {}) == {"f": "+literal\n"}
    assert apply_patch_to_content(None, parse_diff_per_file(diff)[0][1]) == "+literal\n"


@pytest.mark.parametrize("invalid", [
    '--- "a/\\377"\n+++ "b/\\377"\n',
    '--- "a/\\000"\n+++ "b/\\000"\n',
    '--- a/f\n+++ "b/\\z"\n',
    '--- a/f\n+++ "/dev/null"\n',
    "diff --git a/f b/g\nrename from f\nrename to g\n",
    "diff --git a/f b/f\ncopy from old\ncopy to f\n",
    "diff --git a/f b/f\nGIT binary patch\nliteral 6\n",
    "diff --git a/f b/f\nBinary files a/f and b/f differ\n",
    "diff --git a/g b/g\n--- a/f\n+++ b/f\n",
    "--- a/f\n+++ b/g\n",
    "a/f\n+++ b/g\n@@\n-old\n+new\n",
])
def test_invalid_file_headers_abort_before_writes(tmp_path, invalid):
    target = tmp_path / "f"
    target.write_bytes(b"old\n")
    patch = MODIFY + invalid
    with pytest.raises(ValueError):
        parse_diff_per_file(patch)
    with pytest.raises(SmartApplyError):
        smartapply(patch, {"f": "old\n"})
    assert not apply_diff(tmp_path, patch)
    assert not core.smart_apply_patch(tmp_path, patch, "", ARGS).ok
    assert target.read_bytes() == b"old\n"


def test_ordered_envelope_operations_round_trip(tmp_path):
    diff = ("*** Begin Patch\n*** Delete File: f\n*** Add File: f\n+first\n"
            "*** Update File: f\n@@ function\n-first\n+last\n*** End of File\n"
            "*** Add File: blank\n*** Delete File: g\n*** End Patch\n")
    files = {"f": "old\n", "g": "obsolete\n"}
    expected = {"f": "last\n", "blank": ""}
    for path, text in files.items():
        (tmp_path / path).write_bytes(text.encode())
    assert apply_diff(tmp_path, diff)
    assert {p.name: p.read_text() for p in tmp_path.iterdir()} == expected
    assert smartapply(diff, files) == expected
    assert asyncio.run(asmartapply(diff, files)) == expected
    assert apply_patch_to_content("old\n", parse_diff_per_file(diff)[0][1]) == "last\n"


@pytest.mark.parametrize("body", [
    "*** Add File: g\nmissing prefix\n*** End Patch",
    "*** Update File: g\n*** Move to: h\n*** End Patch",
    "*** Add File: g\n+unfinished",
    "*** Delete File: g\n-unexpected\n*** End Patch",
])
def test_bad_envelope_does_not_commit_previous_deletion(tmp_path, body):
    target = tmp_path / "f"
    target.write_text("old\n")
    patch = "*** Begin Patch\n*** Delete File: f\n" + body
    assert not apply_diff(tmp_path, patch)
    with pytest.raises(SmartApplyError):
        smartapply(patch, {"f": "old\n"})
    assert target.read_text() == "old\n"
