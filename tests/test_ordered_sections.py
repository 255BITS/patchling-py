import asyncio
from types import SimpleNamespace

import pytest
from patchling import asmartapply, core, smartapply_detailed
from patchling.applydiff import apply_diff, apply_patch_to_content, is_deletion_patch, parse_diff_per_file


def edit(path, before, after):
    return f"--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-{before}\n+{after}\n"


REMOVE = "--- a/f\n+++ /dev/null\n@@ -1 +0,0 @@\n-a\n"
CREATE = "--- /dev/null\n+++ b/f\n@@ -0,0 +1 @@\n+restored\n"
OTHER = edit("g", "one", "two")


@pytest.mark.parametrize(("diff", "expected"), [
    (edit("f", "a", "b") + OTHER + edit("f", "b", "c"), {"f": "c\n", "g": "two\n"}),
    (REMOVE + CREATE, {"f": "restored\n", "g": "one\n"}),
])
def test_repeated_sections(tmp_path, diff, expected):
    before = {"f": "a\n", "g": "one\n"}
    for path, text in before.items():
        (tmp_path / path).write_text(text)
    assert apply_diff(tmp_path, diff)
    assert {p.name: p.read_text() for p in tmp_path.iterdir()} == expected
    result = smartapply_detailed(diff, before)
    assert result.files == expected
    assert list(dict.fromkeys(r.path for r in result.results)) == [r.path for r in result.results]
    assert all(r.status == "clean" for r in result.results)
    assert asyncio.run(asmartapply(diff, before)) == expected
    joined = parse_diff_per_file(diff)[0][1]
    assert not is_deletion_patch(joined)
    assert apply_patch_to_content(before["f"], joined) == expected["f"]


def test_failed_section_leaves_file_intact(tmp_path, monkeypatch):
    before = {"f": "a\n", "g": "one\n"}
    for path, text in before.items():
        (tmp_path / path).write_text(text)
    def refuse(*args, **kwargs):
        raise RuntimeError("unresolved")
    monkeypatch.setattr(core, "_model_repair", refuse)
    diff = REMOVE + CREATE + OTHER + edit("f", "missing", "bad")
    result = smartapply_detailed(diff, before)
    assert result.files == {"f": "a\n", "g": "two\n"}
    assert [r.status for r in result.results] == ["failed", "clean"]
    assert not apply_diff(tmp_path, diff)
    assert {p.name: p.read_text() for p in tmp_path.iterdir()} == before


def test_cli_repairs_on_previous_result_and_commits_once(tmp_path, monkeypatch):
    path = tmp_path / "f"
    path.write_text("a\n")
    seen = []
    def repair(_path, original, diff, *_args, **_kw):
        seen.append(original)
        assert path.read_text() == "a\n"
        return "b\n" if "-a\n" in diff else "c\n"
    monkeypatch.setattr(core, "_model_repair", repair)
    args = SimpleNamespace(beep=False, max_tokens=1000, applymodel='offline', model_first=True)
    assert core.smart_apply_patch(tmp_path, edit("f","a","b") + edit("f","b","c"), "", args).ok
    assert seen == ["a\n", "b\n"]
    assert path.read_text() == "c\n"


def test_repeated_envelope_sections_survive_parser_round_trip():
    diff = "*** Begin Patch\n*** Update File: f\n@@\n-a\n+b\n*** Update File: f\n@@\n-b\n+c\n*** End Patch"
    joined = parse_diff_per_file(diff)[0][1]
    assert apply_patch_to_content("a\n", joined) == "c\n"
    assert smartapply_detailed(diff, {"f": "a\n"}).files == {"f": "c\n"}
