"""Additional, opt-in local matching. All examples are synthetic."""

import pytest

from patchling.applydiff import _apply_unified
from patchling.core import _try_cli_match

LEFT = ("setup(stage_one, params)", "setup(stage_two, params)", "before()")
RIGHT = ("after()", "finish(stage_two, params)", "finish(stage_one, params)")
OLD = "message = old_label(status)"
NEW = "message = new_label(status)"


def case(skip=0, removed=OLD, added=NEW, left=LEFT, right=RIGHT, stale="}"):
    real = [*left, *([removed] if removed else []), *right]
    rows = [*real]
    rows[skip] = stale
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


def boundary_case(skip=0, **options):
    edge = options.get("left", LEFT)[skip] if skip >= 0 else options.get("right", RIGHT)[skip]
    return case(skip, stale=edge.replace("params", "previous"), **options)


@pytest.mark.parametrize("side", ["start", "end"])
@pytest.mark.parametrize("eol", ["\n", "\r\n"])
def test_short_exact_side_must_reach_the_actual_file_boundary(side, eol):
    if side == "start":
        original, patch = boundary_case(-1, left=LEFT[1:])
        middle = "prefix\n" + original
    else:
        original, patch = boundary_case(0, right=RIGHT[:2])
        middle = original + "suffix\n"

    # The patch's line number is wrong. Only literal source positions count.
    assert attempt(middle, patch) is None
    assert _apply_unified(original, patch, exact_positions=False, edge_context=True) is None
    original = original.replace("\n", eol)
    assert attempt(original, patch) == original.replace(OLD, NEW)


@pytest.mark.parametrize("original,patch", [
    boundary_case(0, left=LEFT[:2]), boundary_case(-1, right=RIGHT[:2]),  # stale on the short side
    boundary_case(-2, left=LEFT[:2]), boundary_case(1, right=RIGHT[:2]),  # not outermost
    boundary_case(-1, left=LEFT[:1]), boundary_case(0, right=RIGHT[:1]),
    boundary_case(0, left=LEFT[:2], right=RIGHT[:2]),
    boundary_case(0, removed="", right=RIGHT[:2]), boundary_case(-1, removed="", left=LEFT[:2]),
    boundary_case(0, removed="x", right=RIGHT[:2]),
    boundary_case(0, right=("done()", "end()")),
    case(0, right=RIGHT[:2], stale="setup(stage_one; previous)"),  # only 15 matching characters
])
def test_boundary_keeps_two_exact_neighbors_on_each_side(original, patch):
    assert attempt(original, patch) is None


def test_last_hunk_can_match_after_an_independent_change():
    original, patch = boundary_case(0, right=RIGHT[:2])
    first = "head\nold\nmiddle\nstart\n"
    original = first + original
    patch = patch.replace("@@ -90", "@@ -1,4 +1,5 @@\n head\n-old\n+new\n+also\n middle\n-start\n+begin\n@@ -90")
    expected = original.replace(first, "head\nnew\nalso\nmiddle\nbegin\n").replace(OLD, NEW)
    # The first hunk fits exactly at its line number.
    assert _try_cli_match("a.txt", original, patch) == ("adapted", expected)
    assert _try_cli_match("a.txt", original, patch, anchored_context=True)[1] == expected
    # A previous hunk's cursor is not the start of the file.
    original, patch = boundary_case(-1, left=LEFT[:2])
    patch = patch.replace("@@ -90", "@@ -1 +1 @@\n-prefix\n+updated\n@@ -90")
    assert attempt("prefix\n" + original, patch) is None


LABEL = "        title_for_section('overview', active, metadata)"
QUOTE = LABEL.replace(" active,", "")
OTHER = "notify_observers(previous)"
REVISED = "notify_observers(current)"


def grouped_case(*, left=LEFT, right=RIGHT, gap=("prepare()", "refresh()", QUOTE, "flush()", "done()"),
                 label=LABEL, removed=OLD, added=(NEW, "update()"), other=OTHER, revised=(REVISED,)):
    real = [*left, *([removed] if removed else []), *(label if s == QUOTE else s for s in gap),
            *([other] if other else []), *right]
    body = [*(" " + s for s in left), *(["-" + removed] if removed else []), *("+" + s for s in added),
            *(" " + s for s in gap), *(["-" + other] if other else []), *("+" + s for s in revised),
            *(" " + s for s in right)]
    count = sum(not s.startswith("-") for s in body)
    header = f"--- a/a.txt\n+++ b/a.txt\n@@ -60,{len(real)} +60,{count} @@"
    return "\n".join(real) + "\n", "\n".join([header, *body]) + "\n"


@pytest.mark.parametrize("eol", ["\n", "\r\n"])
def test_grouped_replacements_keep_the_source_row(eol):
    original, patch = grouped_case()
    original = ("start\n" + original).replace("\n", eol)
    expected = original.replace(OLD, NEW + eol + "update()").replace(OTHER, REVISED)
    assert _apply_unified(original, patch, exact_positions=False, edge_context=True) is None
    assert _apply_unified(original, patch, exact_positions=True, anchored_context=True) is None
    assert attempt(original, patch) == expected
    assert _try_cli_match("a.txt", original, patch, anchored_context=True)[1] == expected


def test_grouped_edits_respect_previous_hunks():
    original, patch = grouped_case()
    first = "@@ -1 +1,2 @@\n-head\n+begin\n+again\n"
    patch = patch.replace("@@ -60", first + "@@ -60")
    assert attempt("head\n" + original, patch) == (
        "begin\nagain\n" + original.replace(OLD, NEW + "\nupdate()").replace(OTHER, REVISED)
    )
    # Even a unique location cannot overlap an earlier replacement.
    assert attempt(original, patch.replace("-head\n", "-" + LEFT[0] + "\n")) is None


@pytest.mark.parametrize("original,patch", [
    grouped_case(left=LEFT[:2]), grouped_case(right=RIGHT[:2]),
    grouped_case(left=("a", "b", "c")), grouped_case(right=("a", "b", "c")),
    grouped_case(gap=("a", QUOTE, "b", "c")), grouped_case(gap=("a", "b", QUOTE, "c")),
    grouped_case(added=()), grouped_case(revised=()), grouped_case(added=("  ",)),
    grouped_case(removed=""), grouped_case(other=""), grouped_case(removed="short"),
    grouped_case(other="short"), grouped_case(other=OLD),
    grouped_case(label=LABEL.replace("active", "x" * 1024)),
    grouped_case(label=LABEL.replace("overview", "overview2")),
    grouped_case(label=LABEL.replace("metadata", "extra")),
    grouped_case(label=QUOTE[1:]), grouped_case(label=QUOTE + " and more"),
    grouped_case(label=QUOTE.replace("title", "x title")),  # short prefix
    grouped_case(label=QUOTE[:-3] + "data" + QUOTE[-3:]),  # short suffix
])
def test_grouped_edits_require_separation_and_a_single_interior_omission(original, patch):
    assert attempt(original, patch) is None


def test_grouped_edits_require_every_anchor_and_all_other_rows():
    original, patch = grouped_case()
    for extra in (OLD, OTHER, "\n".join(LEFT), "\n".join(RIGHT)):
        assert attempt(original + extra + "\n", patch) is None
    for extra in (OLD, OTHER, "refresh()", "prepare()", RIGHT[0]):
        assert attempt(original.replace(extra, extra + "_changed"), patch) is None
    assert attempt(original, patch + "\\ No newline at end of file\n") is None
    assert attempt(original[:-20], patch) is None


@pytest.mark.parametrize("added, fits", [("new(request)", True), ("new(event)", False)])
def test_a_tolerated_context_row_never_hides_a_renamed_name(added, fits):
    # The file calls the same value event_fn above the edit and event below it.
    original = ("def handle(request, event_fn, registry):\n    first()\n    second()\n    old()\n"
                "    third()\n    fourth()\n    last(event)\n")
    patch = ("--- a/a.txt\n+++ b/a.txt\n@@ -1,7 +1,7 @@\n def handle(request, event, registry):\n     first()\n     second()\n"
             f"-    old()\n+    {added}\n     third()\n     fourth()\n     last(event)\n")
    for anchored in (False, True):
        match = _try_cli_match("a.txt", original, patch, anchored_context=anchored)
        assert (match and match[1]) == (original.replace("old()", added) if fits else None)
