import asyncio
import json
from pathlib import Path

import pytest

from patchling import asmartapply, smartapply_detailed
from patchling.applydiff import apply_diff

CASES = json.loads((Path(__file__).parent / "fixtures/line-endings.json").read_text())


@pytest.mark.parametrize("case", CASES, ids=[case["id"] for case in CASES])
def test_file_bytes_after_edit(tmp_path, case):
    original, diff, expected = case["original"], case["diff"], case["expected"]
    target = tmp_path / "f"
    target.write_bytes(original.encode())
    status = case.get("status", "clean")
    assert apply_diff(tmp_path, diff) == (status == "clean")
    assert target.read_bytes() == (expected if status == "clean" else original).encode()
    result = smartapply_detailed(diff, {"f": original})
    assert result.files == {"f": expected}
    assert result.results[0].status == status
    assert asyncio.run(asmartapply(diff, {"f": original})) == {"f": expected}


def test_disk_rejects_overlapping_hunks_without_writing(tmp_path):
    path = tmp_path / "f"
    path.write_bytes(b"one\r\ntwo\r\n")
    diff = "--- a/f\n+++ b/f\n@@ -2 +2 @@\n-two\n+new\n@@ -1 +1 @@\n-one\n+early\n"
    assert not apply_diff(tmp_path, diff)
    assert path.read_bytes() == b"one\r\ntwo\r\n"


def test_disk_retains_literal_plus_prefix(tmp_path):
    diff = "--- /dev/null\n+++ b/f\n@@ -0,0 +1 @@\n++literal\n"
    assert apply_diff(tmp_path, diff)
    assert (tmp_path / "f").read_bytes() == b"+literal\n"
