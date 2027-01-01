"""apply_partial applies each hunk that fits and reports on every one.

The fixture is shared with test/partial.test.js in 255BITS/patchling.
"""

import copy
import json
import random
import re
import time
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
        # Every hunk still names its file. One without a name belongs to the only file.
        again = apply_partial(result.refused_patch, result.files, accept=accept)
        only = next(iter(result.files)) if len(result.files) == 1 else None

        def paths(hunks):
            return sorted(str(hunk.path or (None if hunk.reason == "no_file_header" else only)) for hunk in hunks)

        other = [hunk for hunk in refused if hunk.reason in ("outside_fence", "maybe_already_there")]
        assert paths(again.hunks) == paths(refused), case["id"]
        # The patch is for the returned files, so what did not fit before does not fit now.
        # Only an edit that was refused because of its surroundings in the reply can.
        assert all(hunk.path in paths(other) for hunk in again.hunks if hunk.status != "refused"), case["id"]
        if not other:
            assert again.files == result.files, case["id"]


def ways(file):
    return [
        [f"--- a/{file}", f"+++ b/{file}"], [f"diff --git a/{file} b/{file}", "index 11..22 100644", f"--- a/{file}", f"+++ b/{file}"],
        [f"--- a/{file}"], [f"+++ b/{file}"], [f"Index: {file}"], [f"*** Update File: {file}"], [f"**{file}**"], [f"### `{file}`"],
        [f"In {file}:"],
    ]


def test_every_edit_has_a_report_and_changes_only_the_file_that_the_reply_names():
    pick = random.Random(7).choice
    rows = [f"let v{i} = {i};" for i in range(8)]
    text = "\n".join(rows) + "\n"
    count = {"applied": 0, "already_there": 0, "refused": 0}
    for _ in range(1500):
        files = pick([{"f.js": text}, {"f.js": text, "g.js": text}])
        edits, reply = [], []
        for _ in range(pick([1, 2, 3])):
            file, fence = pick(["f.js", "g.js", "other.js"]), pick(["```diff", "```diff", "```patch", "```", None])
            is_block, body = pick([True, False, False, False]), []
            for _ in range(pick([1, 2])):
                i, added = pick(range(8)), f"let new{len(edits)} = 0;"
                edits.append((file, added))
                if is_block:
                    body += ["<<<<<<< SEARCH", rows[i], "=======", added, ">>>>>>> REPLACE"]
                    continue
                head = pick(["@@", f"@@ -{i + 1},1 +{i + 1},1 @@", f"@@ -{i + 1} +{i + 1}", None])
                body += [*([head] if head else []), "-" + rows[i], "+" + added]
            name, opening = pick(ways(file)), [fence] if fence else []
            above = pick([["Here is the change.", ""], ["- a note"], [""]])
            reply += [*above, *pick([[*name, *opening], [*opening, *name]]), *body, *(["```"] if fence else [])]
        diff = pick(["\n", "\r\n"]).join(reply) + "\n"
        result = apply_partial(diff, files)
        again = apply_partial(result.refused_patch, result.files)
        for file, added in edits:
            report, = (hunk for hunk in result.hunks if added in hunk.text)
            for after in (result.files, again.files):
                assert not any(added in content for name, content in after.items() if name != file), diff
            assert report.path == file or report.path is None and report.status == "refused", diff
            assert (added in result.refused_patch) == (report.status == "refused"), diff
            count[report.status] += 1
        # Nothing of the reply's framing gets into a file.
        assert all(re.fullmatch(r"(?:let (?:v|new)\d+ = \d;\n)+", content) for content in result.files.values()), diff
    assert count["applied"] > 200 and count["refused"] > 200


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


def test_many_search_blocks_for_a_large_file_stay_fast():
    rows = [f"  const value{i} = compute({i});" for i in range(10000)]
    found = [f"  gone{k}();" if k % 2 else rows[40 * k] for k in range(200)]
    diff = "\n".join(f"f\n<<<<<<< SEARCH\n{row}\n=======\n{row}\n  added({k});\n>>>>>>> REPLACE\n" for k, row in enumerate(found))
    started = time.perf_counter()
    result = apply_partial(diff, {"f": "\n".join(rows) + "\n"})
    assert time.perf_counter() - started < 20
    assert all(hunk.status == "refused" if k % 2 else (hunk.status, hunk.line) == ("applied", 40 * k + k // 2 + 1)
               for k, hunk in enumerate(result.hunks))
    assert len(result.files["f"].split("\n")) == len(rows) + 101
