import json
from pathlib import Path

import pytest

from patchling import smartapply


FIXTURE = Path(__file__).parent / "fixtures" / "parity" / "smartapply-fast-paths.json"
CASES = json.loads(FIXTURE.read_text())["cases"]


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["id"])
def test_smartapply_fast_path(case, monkeypatch):
    class ModelRequested(Exception):
        pass

    def fallback(*args, **kwargs):
        raise ModelRequested

    monkeypatch.setattr("patchling.core.call_llm_for_apply_with_think_tool_available", fallback)
    files = {"f.txt": case["original"]}
    if case["expected"] is None:
        with pytest.raises(ModelRequested):
            smartapply(case["diff"], files)
    else:
        assert smartapply(case["diff"], files) == {"f.txt": case["expected"]}
    assert files["f.txt"] == case["original"]
