import json
from pathlib import Path

import pytest

from patchling import SmartApplyError, smartapply


FIXTURE = Path(__file__).parent / "fixtures" / "parity" / "smartapply-replies.json"
CASES = json.loads(FIXTURE.read_text())["cases"]


def part(original, reply, excerpt):
    """The part of a reply that belongs to an excerpt of the original."""
    start = original.index(excerpt)
    below = len(original) - start - len(excerpt)
    return reply[start:len(reply) - below]


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["id"])
def test_smartapply_checks_the_reply(case, monkeypatch):
    def apply(reply):
        requests = []

        def call(path, source, *args, **kwargs):
            requests.append(path)
            return part(case["original"], reply, source)

        monkeypatch.setattr("patchling.core.call_llm_for_apply_with_think_tool_available", call)
        try:
            return smartapply(case["diff"], {"f.txt": case["original"]})
        finally:
            assert len(requests) == 1

    for reply in case["accepts"]:
        assert apply(reply) == {"f.txt": reply}
    for reply in case["rejects"]:
        with pytest.raises(SmartApplyError):
            apply(reply)
