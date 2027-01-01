"""Plan hunk neighborhoods against an immutable source, then assemble checked edits."""

import asyncio
import re
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from itertools import islice

from .applydiff import (
    _AMBIGUOUS, _JS_BLANK, _Index, _parse_hunks, _split_lines, apply_patch_to_content, row_check,
)
from .editblocks import split_lines_keep_ends

_RADIUS = 60
_MARKER = "\\ No newline at end of file"


@dataclass
class _Window:
    start: int
    end: int
    left: int
    right: int
    ops: list
    patch: str
    allows: Callable


def _anchor_key(line):
    return line.strip(_JS_BLANK).replace("'", '"')


def _locate(ops, positions, keys, lines):
    """All recognizable old-side anchors must agree on one offset."""
    old = [(kind, text) for kind, text in ops if kind != "add"]
    anchors = [(offset, key) for offset, (_, text) in enumerate(old)
               if re.search(r"\w", key := _anchor_key(text)) and key in positions]
    if not anchors:
        return None
    # Start from the rarest anchor. A second candidate settles it, however many there are.
    rare, key = min(anchors, key=lambda anchor: len(positions[anchor[1]]))
    candidates = list(islice(
        (i - rare for i in positions[key] if 0 <= i - rare <= len(lines) - len(old)
         and all(keys[i - rare + offset] == anchor for offset, anchor in anchors)), 2))
    if len(candidates) != 1:
        return None
    start, = candidates
    # A unique context anchor can survive while its edit target moves away.
    # Fuzzy deletions must resemble the row or be bracketed by exact rows.
    for i, (kind, text) in enumerate(old):
        if kind != "del" or _anchor_key(text) == _anchor_key(lines[start + i]):
            continue
        if (i == 0 or i + 1 == len(old) or old[i - 1][1] != lines[start + i - 1]
                or old[i + 1][1] != lines[start + i + 1]):
            return None
    return start, start + len(old)


def _plan(raw, patch):
    if re.search(r'^[ \t]+@@', patch, re.MULTILINE):
        return None
    lines = [line.rstrip('\r\n') for line in raw]
    keys = [_anchor_key(line) for line in raw]
    positions = defaultdict(list)
    for i, key in enumerate(keys):
        positions[key].append(i)
    windows = []
    index = _Index(lines)
    cursor = 0
    for hunk in re.split(r"(?=^@@)", patch, flags=re.MULTILINE):
        if not hunk.startswith("@@"):
            continue
        if re.search(r"^(?:diff --git |--- [^\n]*\n\+\+\+ )", hunk, flags=re.MULTILINE):
            return None
        parsed = _parse_hunks(hunk, strict_headers=False)
        if not parsed or parsed is _AMBIGUOUS or len(parsed) != 1:
            return None
        _, ops = parsed[0]
        if any(kind == "context" and text.strip() in {"..", "...", "....", "…"} for kind, text in ops):
            return None
        span = _locate(ops, positions, keys, lines)
        if span is None or span[0] < cursor:
            return None
        start, end = span
        cursor = end
        left, right = max(0, start - _RADIUS), min(len(raw), end + _RADIUS)
        row = start - left + 1
        new_count = sum(kind != "del" for kind, _ in ops)
        original_header, *body = _split_lines(hunk)
        section = original_header[2:].partition("@@")[2]
        header = f"@@ -{row},{end-start} +{row},{new_count} @@{section}"
        local_patch = "\n".join([header, *body])
        windows.append(_Window(start, end, left, right, ops, local_patch, row_check(index, ops)))
    return windows


def removes_final_newline(patch):
    """Whether the last hunk asks for a final line without a line break in a terminated file.

    A marker on the last old row contradicts such a file. It is a mistake and does not ask for that.
    But a diff repeats a row only to change the line break.
    """
    rows = re.split(r"\r\n|\r|\n", patch.rstrip("\r\n"))
    if rows[-1] != _MARKER:
        return False
    repeated = "-" + rows[-2][1:] if len(rows) > 1 and rows[-2].startswith("+") else None
    while len(rows) > 1 and (rows[-1].startswith("+") or rows[-1] == _MARKER and rows[-2].startswith("+")):
        rows.pop()
    return rows[-1] != _MARKER or len(rows) > 1 and rows[-2] == repeated


def _replacement(raw, win, response):
    """Verify padding and context; splice original bytes for every retained line."""
    lines = _split_lines(response)
    new_count = sum(kind != "del" for kind, _ in win.ops)
    if len(lines) != win.start - win.left + new_count + win.right - win.end:
        return None
    i = 0
    for line in raw[win.left:win.start]:
        if lines[i] != line.rstrip("\r\n"):
            return None
        i += 1
    pos = run = win.start
    result = []
    for k, (kind, _) in enumerate(win.ops):
        if kind == "add":
            added = lines[i]
            if not win.allows(k, added, run, _anchor_key):
                return None
            neighbor = raw[max(win.start, pos - 1)]
            ending = neighbor[len(neighbor.rstrip("\r\n")):]
            if not ending:
                prev = raw[pos - 2] if pos >= 2 else ""
                ending = prev[len(prev.rstrip("\r\n")):] or "\n"
            if result and not result[-1].endswith(("\r", "\n")):
                result[-1] += ending
            result.append(added + ending)
            i += 1
        else:
            if kind == "context":
                if lines[i] != raw[pos].rstrip("\r\n"):
                    return None
                result.append(raw[pos])
                i += 1
                run = pos + 1
            pos += 1
    for line in raw[win.end:win.right]:
        if lines[i] != line.rstrip("\r\n"):
            return None
        i += 1
    if (win.end == len(raw) and result and win.ops[-1][0] == "add"
            and (removes_final_newline(win.patch) if raw[-1].endswith(("\r", "\n"))
                 else win.patch.endswith(_MARKER) or "\n" + _MARKER not in win.patch)):
        result[-1] = result[-1].rstrip("\r\n")
    return "".join(result)


def _repair_steps(original, patch, unwrap, force_model):
    """Yield model requests, receive each reply, and return the validated splice."""
    raw = split_lines_keep_ends(original)
    windows = _plan(raw, patch)
    if not windows or (len(windows) == 1 and windows[0].left == 0 and windows[0].right == len(raw)):
        return (yield original, patch, False)
    pieces = []
    cursor = 0
    for win in windows:
        region = "".join(raw[win.left:win.right])
        clean = None if force_model or len(windows) == 1 else apply_patch_to_content(region, win.patch, marker_wins=False)
        updated = clean if clean is not None else (yield region, win.patch, True)
        edit = _replacement(raw, win, updated)
        if edit is None and clean is None:
            unwrapped = unwrap(updated, region)
            if unwrapped != updated:
                edit = _replacement(raw, win, unwrapped)
        if edit is None:
            return None
        pieces.extend(raw[cursor:win.start])
        pieces.append(edit)
        cursor = win.end
    pieces.extend(raw[cursor:])
    return "".join(pieces)


def _next_repair(steps, reply):
    """Advance the plan to its next model request or its final file contents."""
    try:
        return steps.send(reply), None
    except StopIteration as finished:
        return None, finished.value


def repair_with_windows(original, patch, repair, unwrap, *, force_model=False):
    steps = _repair_steps(original, patch, unwrap, force_model)
    reply = None
    while True:
        request, result = _next_repair(steps, reply)
        if request is None:
            return result
        reply = repair(*request)


async def arepair_with_windows(original, patch, repair, unwrap):
    steps = _repair_steps(original, patch, unwrap, False)
    reply = None
    while True:
        # Anchor lookup and splicing may scan a large file.
        request, result = await asyncio.to_thread(_next_repair, steps, reply)
        if request is None:
            return result
        reply = await repair(*request)


def pending_window(section, decision):
    """A recovery request needs a unique bracketed span and exact deletions.

    Only expose the hunk's own source neighborhood. The ordinary repair
    planner may choose a full-file request. Recovery must never widen one.
    """
    if section.literal or any(nl for _, _, nl in decision.ops):
        return None
    raw = split_lines_keep_ends(section.original)
    windows = _plan(raw, decision.raw)
    if not windows or len(windows) != 1:
        return None
    win, = windows
    if (win.start, win.end) != (decision.start, decision.end):
        return None
    old = [(k, text) for k, text in win.ops if k != "add"]
    if (not old or old[0][0] != "context" or old[-1][0] != "context"
            or not any(k == "add" for k, _ in win.ops)):
        return None
    lines = [s.rstrip("\r\n") for s in raw[win.start:win.end]]
    if (not lines[0].strip() or not lines[-1].strip()
            or lines[0] != old[0][1] or lines[-1] != old[-1][1]
            or any(k == "del" and text != line for (k, text), line in zip(old, lines))):
        return None
    win.left, win.right = win.start, win.end
    win.patch = re.sub(r"^@@ -\d+,(\d+) \+\d+,", r"@@ -1,\1 +1,", win.patch)
    return "".join(raw[win.start:win.end]), win


def verify_pending(section, decision, win, response=None, *, reuse=False):
    """Validate an exact splice. Only the original proposal can supply new text."""
    from . import core
    from .applydiff import _Hunk, _replay_hunks

    raw = split_lines_keep_ends(section.original)
    region = "".join(raw[win.start:win.end])
    current = iter(raw[win.start:win.end])
    ops = []
    for kind, text, marker in decision.ops:
        if kind != "add":
            source = next(current).rstrip("\r\n")
            if kind == "del" and source != text:
                raise core._RejectedRepair("Changed deletion", "deletion_mismatch")
            text = source
        ops.append((kind, text, marker))
    expected = _replay_hunks(region, [_Hunk(0, ops)], False)
    if not reuse:
        if not isinstance(response, str):
            raise core._RejectedRepair("No usable reply", "empty_reply")
        edited = _replacement(raw, win, response)
        if edited is None:
            edited = _replacement(raw, win, core.strip_bad_output(response, region))
        core._validated_rewrite(decision.record["path"], region, win.patch, edited, cli=True)
        if edited != expected:
            raise core._RejectedRepair("Nonliteral change in the repair window")
    decision.accept("repair", win.start, ops)
