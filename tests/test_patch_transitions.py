import asyncio
import json
from pathlib import Path

import pytest

from patchling import asmartapply, smartapply_detailed
from patchling.applydiff import apply_diff


CASES = json.loads((Path(__file__).parent / "fixtures/parity/patch-transitions.json").read_text())["cases"]


@pytest.mark.parametrize("case", CASES, ids=[case["id"] for case in CASES])
def test_patch_transitions(tmp_path, case):
    diff, files, expected = case["diff"], case["original"], case["expected"]
    for path, text in files.items():
        (tmp_path / path).write_text(text)
    assert apply_diff(tmp_path, diff)
    assert {p.name: p.read_text() for p in tmp_path.iterdir()} == expected
    result = smartapply_detailed(diff, files)
    assert result.files == expected
    assert all(file.status == ("clean" if file.path in expected else "deleted") for file in result.results)
    assert asyncio.run(asmartapply(diff, files)) == expected


def test_deletion_reports_a_change_only_once(tmp_path):
    diff = "--- a/empty\n+++ /dev/null\n"
    (tmp_path / "empty").touch()
    assert apply_diff(tmp_path, diff)
    assert not (tmp_path / "empty").exists()
    assert not apply_diff(tmp_path, diff)


def test_failed_local_hunk_preserves_the_input_for_retry(tmp_path):
    (tmp_path / "list").write_text("one\ntwo\n")
    (tmp_path / "note").write_text("keep\n")
    diff = ("--- a/list\n+++ b/list\n@@ -1,0 +2 @@\n+insert\n"
            "--- a/note\n+++ b/note\n@@ -1 +1 @@\n-missing\n+replacement\n")
    assert not apply_diff(tmp_path, diff)
    assert (tmp_path / "list").read_text() == "one\ntwo\n"
    assert (tmp_path / "note").read_text() == "keep\n"
