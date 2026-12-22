"""The portable executor contract shared with the JavaScript and Rust packages."""

import copy
import json
from pathlib import Path

import pytest

from patchling import PatchError, apply_anchored
from patchling.applydiff import apply_diff

CASES = json.loads((Path(__file__).parent / "fixtures" / "executor-contract.json").read_bytes())["cases"]


def _snapshot(root):
    return {path.relative_to(root).as_posix(): path.read_bytes().decode("utf-8")
            for path in root.rglob("*") if path.is_file()}


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["id"])
def test_anchored(case):
    files = copy.deepcopy(case["original"])
    expected = case["anchored"]
    if "files" in expected:
        assert apply_anchored(case["diff"], files) == expected["files"]
    else:
        with pytest.raises(PatchError) as refused:
            apply_anchored(case["diff"], files)
        assert (refused.value.code, refused.value.path) == (expected["code"], expected["path"])
    assert files == case["original"]


@pytest.mark.parametrize("case", [c for c in CASES if "strict" in c], ids=lambda case: case["id"])
def test_strict_on_disk(case, tmp_path):
    root = tmp_path / "outer" / "project"
    root.mkdir(parents=True)
    for path, text in case["original"].items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode("utf-8"))
    result = apply_diff(root, case["diff"])
    expected = case["strict"]
    assert _snapshot(root) == expected.get("files", case["original"])
    if expected.get("refused"):
        assert result is False
    assert _snapshot(tmp_path).keys() == {f"outer/project/{path}" for path in _snapshot(root)}
