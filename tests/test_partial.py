"""apply_partial applies each hunk that fits and reports on every one.

The fixture is shared with test/partial.test.js in 255BITS/patchling.
"""

import copy
import json
from dataclasses import asdict
from pathlib import Path

import pytest

from patchling import HunkReport, apply_partial
from patchling.applydiff import _patch_groups

CASES = json.loads((Path(__file__).parent / "fixtures" / "partial-patches.json").read_text(encoding="utf-8"))["cases"]
F = "--- a/f\n+++ b/f\n"
GAME = "let speed = 1;\nlet lives = 3;\n"


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["id"])
def test_shared_cases(case):
    files = copy.deepcopy(case["original"])
    result = apply_partial(case["diff"], files, accept=case.get("accept"))
    assert files == case["original"], "the input stays as it is"
    assert result.files == case["files"]
    reports = [json.loads(json.dumps(asdict(hunk))) for hunk in result.hunks]
    for report in reports:
        assert isinstance(report.pop("message"), str) == (report["status"] == "refused")
    empty = {name: value for name, value in asdict(HunkReport(None, 0, "")).items() if name != "message"}
    assert reports == [{**empty, **hunk} for hunk in case["hunks"]]
    assert result.refused_patch == case["refusedPatch"]


def test_every_header_has_a_report_and_every_refused_hunk_is_in_the_refused_patch():
    def headers(text):
        return sum(line.startswith("@@") for line in text.splitlines())

    for case in CASES:
        accept = case.get("accept")
        result = apply_partial(case["diff"], case["original"], accept=accept)
        assert headers("\n".join(hunk.text for hunk in result.hunks)) == headers(case["diff"]), case["id"]
        refused = [hunk for hunk in result.hunks if hunk.status == "refused"]
        assert bool(result.refused_patch) == bool(refused), case["id"]
        if any(hunk.reason == "outside_fence" for hunk in refused):
            continue  # Without the fences it is an edit.
        # The patch is for the returned files, so what did not fit before does not fit now.
        again = apply_partial(result.refused_patch, result.files, accept=accept)
        assert sorted((str(h.path), h.status) for h in again.hunks) == sorted((str(h.path), h.status) for h in refused), case["id"]
        assert again.files == result.files, case["id"]


def test_refused_patch_can_be_applied_once_the_file_allows_it():
    diff = (f"{F}@@ -1,1 +1,2 @@\n let speed = 1;\n+let more = 1;\n"
            "@@ -2,2 +3,3 @@\n let lives = 3;\n let score = 0;\n+let time = 9;\n")
    result = apply_partial(diff, {"f": GAME})
    assert result.refused_patch == f"{F}@@ -3,2 +3,3 @@\n let lives = 3;\n let score = 0;\n+let time = 9;\n"
    assert len(_patch_groups(result.refused_patch)) == 1
    later = apply_partial(result.refused_patch, {"f": result.files["f"] + "let score = 0;\n"})
    assert later.files["f"] == "let speed = 1;\nlet more = 1;\nlet lives = 3;\nlet score = 0;\nlet time = 9;\n"
    assert (later.hunks[0].offset, later.refused_patch) == (0, "")


@pytest.mark.parametrize("diff", [
    f"```diff\n{F}@@\n-let speed = 1;\n",
    "*** Begin Patch\n*** Update File: f\n@@\n-let speed = 1;\n",
    f"{F}@@ -1,1 +1,1 @@\n-let speed = 1;\n",
])
def test_refused_patch_keeps_an_edit_that_was_cut_off_incomplete(diff):
    for _ in range(3):
        result = apply_partial(diff, {"f": GAME})
        assert (result.files["f"], [hunk.reason for hunk in result.hunks]) == (GAME, ["cut_off"])
        diff = result.refused_patch


def test_accept_takes_public_method_names_only():
    with pytest.raises(ValueError, match="whitespace, names, context, line_number"):
        apply_partial(F, {"f": GAME}, accept=["fuzzy"])
    with pytest.raises(TypeError):
        apply_partial(F, {"f": GAME}, accept="exact")
    with pytest.raises(TypeError):
        apply_partial(None, {})
    with pytest.raises(TypeError):
        apply_partial(F, None)
    with pytest.raises(TypeError):
        apply_partial(f"{F}@@\n-a\n+b\n", {"f": b"a\n"})
    diff = f"{F}@@\n-let speed = 1;\n+let speed = 9;\n"
    assert apply_partial(diff, {"f": GAME}, accept=(name for name in ("whitespace",))).hunks[0].status == "applied"


def test_many_hunks_for_a_file_with_many_copies_stay_fast():
    rows = [f"  value = {i % 7};" for i in range(10000)]
    diff = F + "".join(f"@@ -{40 * k + 2},1 +{40 * k + 2},1 @@\n-{rows[40 * k + 1]}\n+  changed{k}();\n" for k in range(250))
    hunks = apply_partial(diff, {"f": "\n".join(rows) + "\n"}).hunks
    assert all((hunk.status, hunk.offset, hunk.line) == ("applied", 0, 40 * k + 2) for k, hunk in enumerate(hunks))
