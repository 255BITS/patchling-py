import json
from pathlib import Path

import pytest

from patchling import core
from patchling.applydiff import llm_output_respects_diff

CASES = json.loads((Path(__file__).parent / "fixtures" / "repair-checks.json").read_text(encoding="utf-8"))["cases"]


@pytest.mark.parametrize("case", CASES, ids=[case["id"] for case in CASES])
def test_repair_check(case, monkeypatch):
    original, diff, reply, accepted = (case[key] for key in ("original", "diff", "reply", "accepted"))
    assert llm_output_respects_diff(original, reply, diff) is accepted
    files, calls = {"f": original}, []
    with pytest.raises(core.SmartApplyError):  # No local step may guess.
        core.smartapply(diff, files, local_only=True)

    def repair(*_args, **_kwargs):
        calls.append(1)
        return reply

    monkeypatch.setattr(core, "call_llm_for_apply", repair)
    if accepted:
        assert core.smartapply(diff, files, api_key="test") == {"f": reply}
        assert calls
    else:
        with pytest.raises(core.SmartApplyError):
            core.smartapply(diff, files, api_key="test")
    assert files == {"f": original}  # The input stays as it is.
