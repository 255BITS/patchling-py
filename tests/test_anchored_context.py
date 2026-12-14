"""Additional, opt-in local matching. All examples are synthetic."""

import pytest

from patchling.applydiff import _apply_unified
from patchling.core import _try_cli_match

LEFT = ("setup(stage_one, params)", "setup(stage_two, params)", "before()")
RIGHT = ("after()", "finish(stage_two, params)", "finish(stage_one, params)")
OLD = "message = old_label(status)"
NEW = "message = new_label(status)"


def case(skip=0, removed=OLD, added=NEW, left=LEFT, right=RIGHT):
    real = [*left, *([removed] if removed else []), *right]
    rows = [*real]
    rows[skip] = "}"
    count = len(real)
    body = [" " + line for line in rows[:len(left)]]
    if removed:
        body.append("-" + removed)
    if added:
        body.append("+" + added)
    body.extend(" " + line for line in rows[-len(right):])
    header = f"--- a/a.txt\n+++ b/a.txt\n@@ -90,{count} +90,{count + bool(added) - bool(removed)} @@"
    return "\n".join(real) + "\n", "\n".join([header, *body]) + "\n"


def attempt(original, patch):
    return _apply_unified(original, patch, exact_positions=False, edge_context=True, anchored_context=True)


@pytest.mark.parametrize("skip", [0, 1, -2, -1])
@pytest.mark.parametrize("removed", [OLD, ""])
@pytest.mark.parametrize("eol", ["\n", "\r\n"])
def test_one_stale_row_keeps_the_original(skip, removed, eol):
    original, patch = case(skip, removed)
    original = original.replace("\n", eol)
    expected = original.replace(OLD, NEW) if removed else original.replace("after()", NEW + eol + "after()")
    assert attempt(original, patch) == expected


def test_fallback_is_explicit_and_cannot_bypass_exact_positions():
    original, patch = case(0, "")
    # A second hunk with separate edits rules out the older changes-only path.
    original += "go\nand\nend\n"
    patch += "@@ -97,3 +97,3 @@\n-go\n+begin\n and\n-end\n+finish\n"
    assert _try_cli_match("a.txt", original, patch) is None
    assert _apply_unified(original, patch, exact_positions=True, anchored_context=True) is None
    assert _try_cli_match("a.txt", original, patch, anchored_context=True)[1] == attempt(original, patch)


@pytest.mark.parametrize("unsafe", [
    "two mismatches", "no anchor before", "no anchor after", "no unique removal", "moved removal",
    "two edits", "marker", "duplicate", "second hunk fails", "unrelated hunk before",
])
def test_no_guessing(unsafe):
    original, patch = case()
    if unsafe == "two mismatches":
        patch = patch.replace(RIGHT[-1], "other")
    elif unsafe == "no anchor before":
        original += LEFT[1] + "\n"
    elif unsafe == "no anchor after":
        original += "\n".join(RIGHT) + "\n"
    elif unsafe == "no unique removal":
        original += OLD + "\n"
    elif unsafe == "moved removal":
        original = original.replace(OLD, "already edited") + OLD + "\n"
    elif unsafe == "two edits":
        original = original.replace("after()", "gap()\nextra()\nafter()")
        patch = patch.replace(" after()", " gap()\n-extra()\n+added()\n after()").replace(",7", ",9")
    elif unsafe == "marker":
        patch += "\\ No newline at end of file\n"
    elif unsafe == "duplicate":
        original *= 2
    elif unsafe == "second hunk fails":
        patch += "@@ -108 +108 @@\n-unrelated\n+added\n"
    else:
        patch = patch.replace("@@ -90", "@@ -1 +1 @@\n-" + LEFT[0] + "\n+earlier\n@@ -90")
    assert attempt(original, patch) is None


@pytest.mark.parametrize("original,patch", [
    case(2), case(-3), case(added=""), case(removed="short"),
    case(left=LEFT[:2]), case(right=RIGHT[:2]), case(added="   "),
    case(removed="", right=RIGHT[:2] + ("short",)),
])
def test_protect_adjacent_rows_and_weak_or_destructive_edits(original, patch):
    assert attempt(original, patch) is None
