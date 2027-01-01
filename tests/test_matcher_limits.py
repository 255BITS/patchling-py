"""Large or repetitive input. The CPU limits are far above the expected time."""

import time

import pytest

from patchling import PatchError, apply_anchored, core, smartapply
from patchling.applydiff import (
    _context_anchor_score, _Rows, apply_changes_only, apply_patch_to_content,
    llm_output_respects_diff,
)
from patchling.core import strip_think_tags, swallow_reasoning


@pytest.fixture(autouse=True)
def cpu_limit():
    start = time.process_time()
    yield
    assert time.process_time() - start < 5


def _calls(n):
    return [f"    value_{i} = compute(request, {i * 7919}, 'k{i}')" for i in range(n)]


def _patch(*hunks):
    return "--- a/f\n+++ b/f\n" + "".join("@@\n" + "\n".join(rows) + "\n" for rows in hunks)


def test_one_stale_line_among_many_hunks():
    lines = _calls(20_000)
    text = "\n".join(lines) + "\n"
    patch = _patch(*([f" {lines[i - 1].replace('request', 'req') if i == 5000 else lines[i - 1]}",
                      f"-{lines[i]}", "+changed", f" {lines[i + 1]}"] for i in range(50, 20_000, 50)))
    expected = "".join("changed\n" if i and i % 50 == 0 else line + "\n" for i, line in enumerate(lines))
    assert apply_changes_only(text, patch) == expected
    assert llm_output_respects_diff(text, expected, patch)
    assert not llm_output_respects_diff(text, expected + "more\n", patch)


def test_many_labelled_hunks():
    rows = [line for i in range(30_000) for line in (f"def f{i}():", f"    a({i})", "    return x")]
    patch = "*** Begin Patch\n*** Update File: f\n" + "".join(
        f"@@ def f{i}():\n-    a({i})\n+    b\n" for i in range(0, 30_000, 30)) + "*** End Patch\n"
    expected = "".join("    b\n" if i % 90 == 1 else row + "\n" for i, row in enumerate(rows))
    assert apply_anchored(patch, {"f": "\n".join(rows) + "\n"}) == {"f": expected}
    assert apply_changes_only("\n".join(rows) + "\n", patch) == expected


@pytest.mark.parametrize("count", [1, 9])  # A few labels scan the file. More of them use a map.
def test_a_label_must_name_one_row(count):
    text = "class A:\n  x\nclass B:\n  x\n"
    lines = "".join(f"v{i}\n" for i in range(count - 1)) + text
    edits = "".join(f"@@ v{i}\n-v{i}\n+w{i}\n" for i in range(count - 1))
    patch = "*** Begin Patch\n*** Update File: f\n" + edits + "@@ class B:\n-  x\n+  y\n*** End Patch\n"
    expected = lines.replace("v", "w")[:-2] + "y\n"
    assert apply_anchored(patch, {"f": lines})["f"] == expected
    with pytest.raises(PatchError) as refused:
        apply_anchored(patch, {"f": "  class B:\n" + lines})
    assert refused.value.code == "ambiguous"


def test_insertion_below_a_removed_line():
    lines = _calls(20_000)
    patch = _patch([" a line that was removed", f" {lines[9000]}", "+new", f" {lines[9001]}"])
    lines[9001:9001] = ["new"]
    assert apply_changes_only("\n".join(_calls(20_000)), patch) == "\n".join(lines)


@pytest.mark.parametrize("missing", [
    "@@\n" + " a\n" * 10_000 + "-b\n+c\n",
    "f\n<<<<<<< SEARCH\n" + "a\n" * 10_000 + "b\n=======\nc\n>>>>>>> REPLACE\n",
])
def test_repetitive_block_that_is_missing(missing):
    patch = missing if missing.startswith("f") else "--- a/f\n+++ b/f\n" + missing
    assert apply_patch_to_content("a\n" * 20_000, patch) is None
    with pytest.raises(ValueError):
        apply_anchored(patch, {"f": "a\n" * 20_000})


def test_repetitive_hunk_reaches_the_model_quickly(monkeypatch):
    def refuse(*args, **kwargs):
        raise RuntimeError("model requested")

    monkeypatch.setattr(core, "call_llm_for_apply_with_think_tool_available", refuse)
    patch = "--- a/f\n+++ b/f\n@@\n" + " a\n" * 10_000 + "-b\n+c\n"
    with pytest.raises(RuntimeError, match="model requested"):
        smartapply(patch, {"f": "a\n" * 20_000})


def test_a_reply_that_scatters_the_added_rows():
    source, added = ([f"{name}(ctx, v{i})" for i in range(1000)] for name in ("call", "use"))
    patch = _patch([f" {line}" for line in ["stale()", *source[1:]]] + [f"+{line}" for line in added])
    reply = "".join(f"{new}\n{old}\n" for new, old in zip(added, source))
    assert llm_output_respects_diff("\n".join(source) + "\n", reply, patch)


def test_many_edit_blocks():
    lines = [f"v{i}" for i in range(20_000)]
    patch = "f\n" + "".join(
        f"<<<<<<< SEARCH\nv{i}\n=======\nx{i}\n>>>>>>> REPLACE\n" for i in range(0, 20_000, 50))
    assert apply_patch_to_content("\n".join(lines), patch) == "\n".join(
        line if i % 50 else f"x{i}" for i, line in enumerate(lines))


def test_an_edit_block_can_join_cr_and_lf():
    # Removing b leaves "a\r" above an empty "\n" row. Together they are one CRLF.
    text = "a\rb\n\nc\n"
    patch = "f\n<<<<<<< SEARCH\nb\n=======\n>>>>>>> REPLACE\n<<<<<<< SEARCH\na\nc\n=======\nd\n>>>>>>> REPLACE\n"
    assert apply_patch_to_content(text, patch) == "d\r\n"


def test_nearest_copy_wins_and_an_earlier_one_breaks_the_tie():
    rows = _Rows("x y x y x y x y".split())
    assert list(rows.blocks(["x", "y"], 1)) == [2, 4, 6]
    assert list(rows.blocks(["x", "y"], 1, 5)) == [4, 6, 2]
    assert list(rows.blocks(["x", "z"], 0, 5)) == []


def test_best_match_prefers_the_highest_then_the_first_score():
    rows = _Rows(["compute(a1)", "compute(ab)", "compute(b1)", "compute(a1)", "other"])
    assert rows.best_match("compute(a1)", 1, 5, .5) == 3
    assert rows.best_match("compute(a2)", 0, 5, .5) == 0
    assert rows.best_match("compute(a2)", 0, 5, .5, backwards=True) == 3
    assert rows.best_match("compute(a2)", 0, 5, .95) is None
    score = 20 / 22  # Ten of eleven characters match.
    assert rows.best_match("compute(a2)", 0, 5, score) is None
    assert rows.best_match("compute(a2)", 0, 5, score, inclusive=True) == 0


def test_long_lines_only_match_when_trivially_equal():
    line = "x" * 1024
    assert _context_anchor_score(line, line[:-1] + "y") > .9
    assert _context_anchor_score(line + "x", line + "y") == 0
    assert _context_anchor_score(line + "x ;", line + "x") == 1


def test_a_short_line_keeps_split_surrogates_apart():
    patch = "--- a/f\n+++ b/f\n@@ -9,1 +9,2 @@\n \U0001f642;\n+new\n"
    assert apply_changes_only("\ud83d\ude42\nb\n", patch) is None
    assert apply_changes_only("\U0001f642\nb\n", patch) == "\U0001f642\nnew\nb\n"


def test_unfinished_reasoning():
    text = "> Reasoning\n" * 5000 + "Reasoned\n" * 5000
    assert swallow_reasoning(text, True) == (text, "")
    assert strip_think_tags("done" + "<think>" * 20_000) == "done"
    assert strip_think_tags("a<think>b</think>c<think>d</think>\n<think>e") == "ac"
