"""Apply each hunk that fits and report on every one. Nothing here calls a model."""

from __future__ import annotations

import re
from bisect import bisect_left
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from itertools import accumulate
from typing import Any

from ._errors import PatchError
from ._hunks import Decision, _Source
from .applydiff import (
    _ALREADY_THERE, _AMBIGUOUS, _END_OF_FILE, _HUNK_HEADER_RE, _IDENT_RE, UNCLEAR, _apply_unified, _check_file_operation,
    _content_lines, _drops_newline, _edit_body, _file_operation, _has_text, _Hunk, _hunk_offset, _Index, _indexed, _literal_cr,
    _refuse_repeated, _replay_hunks, _Rows, _split_lines, changed_rows, check_arguments, check_header_target,
    check_memory_path, drift_copies, drop_restated_row, locate_block, loose_edits, place_drifted, read_hunks, read_reply,
    repeated,
)
from .editblocks import (
    BLANK, BlockFile, _copies, _elides_file, _locate, framing, header_pair, read_edit_blocks, starts_patch,
)

# From strict to loose. The last one is used only on request.
METHODS = ("exact", "whitespace", "names", "context", "line_number")

# The code and the message of each reason.
_REASONS = {
    "ambiguous_match": ("ambiguous", "The hunk fits several places."),
    "maybe_already_there": ("ambiguous", "The added lines may already be there."),
    "ambiguous_path": ("ambiguous", "The header can name two files."),
    "no_anchor": ("no_match", "No single place in the file looks like the old lines."),
    "deletion_mismatch": ("no_match", "A removed line differs from the file."),
    "context_mismatch": ("no_match", "A context line differs from the file."),
    "newline_mismatch": ("no_match", "The end-of-file marker does not match the file."),
    "unverified_gap": ("no_match", "The file has other lines between the old lines."),
    "label_mismatch": ("no_match", "The label after @@ rules out every match."),
    "overlapping_hunk": ("no_match", "An earlier hunk changed the same lines."),
    "unclear_names": ("no_match", "The file may have renamed a name that the added lines use."),
    "not_accepted": ("no_match", "The hunk fits only with a method that the caller did not accept."),
    "malformed_hunk": ("invalid_patch", "The hunk cannot be read."),
    "no_hunk": ("invalid_patch", "No hunk follows the file header."),
    "cut_off": ("invalid_patch", "The reply ends before this edit is complete."),
    "no_file_header": ("invalid_patch", "No complete header names the file."),
    "outside_fence": ("invalid_patch", "The edit is outside the patch or its fences."),
    "unsupported_section": ("invalid_patch", "The file section is invalid, or a rename, copy, link or binary patch."),
    "unreadable_reply": ("invalid_patch", "The reply mixes formats, or has an edit that is incomplete or has no usable form."),
    "elided_file": ("invalid_patch", "The whole-file block leaves out part of the file."),
    "unsafe_path": ("unsafe_path", "The path is unsafe."),
    "missing_file": ("missing_file", "The file is missing."),
    "already_exists": ("already_exists", "The file already has other content."),
    "incomplete_deletion": ("incomplete_deletion", "The deletion does not match the whole file."),
}


@dataclass
class HunkReport:
    """What happened to one hunk. All lines are one-based lines of the returned file."""

    path: str | None
    """The file, or None if the reply does not name it."""
    index: int
    """The number of the hunk among those for this path, from 1."""
    text: str
    """The hunk as it stands in the reply, without a final line break."""
    status: str = "refused"
    """`applied`, `already_there` or `refused`."""
    method: str | None = None
    """The loosest method it needed. Also set for the reason `not_accepted`."""
    line: int | None = None
    """Where its first line is now."""
    declared: int | None = None
    """The line that its header names, moved along with the edits above it."""
    offset: int | None = None
    """How far below the declared line it fitted, or None without a line number."""
    places: list[int] = field(default_factory=list)
    """Every line where it could go, so that a caller can choose one."""
    names: list[tuple[str, str]] = field(default_factory=list)
    """The names rewritten in its added lines, as (old, new)."""
    code: str | None = None
    """The stable code of a refusal, as in PatchError."""
    reason: str | None = None
    """The stable reason of a refusal."""
    message: str | None = None
    """The same in a sentence, which can change."""


@dataclass
class PartialResult:
    """The outcome of `apply_partial`."""

    files: dict[str, str]
    """A new map with every applied hunk."""
    hunks: list[HunkReport]
    """One report for each hunk, in the order of the reply."""
    refused_patch: str
    """The refused hunks as a patch for `files`, or an empty string."""


class _Item:
    """A report with its rows still counted from zero. `declared` is the row that the header names."""

    def __init__(self, path, text, header=None, body=()):
        self.report = HunkReport(path, 0, text if body else re.sub(r"(?:\r\n|\r|\n)\Z", "", text))
        self.row: int | None = None
        self.places: list[int] = []
        self.declared = _declared_row(header)
        self.header = header
        self.body = list(body)
        self.hunk: Any = None

    @property
    def refused(self):
        return self.report.status == "refused"

    def refuse(self, reason, places=()):
        report = self.report
        report.status, report.reason = "refused", reason
        report.code, report.message = _REASONS[reason]
        self.places = list(places)

    def settle(self, status, row, places=None):
        self.report.status = status
        self.report.offset = None if row is None or self.declared is None else row - self.declared
        self.row = row
        self.places = list(places) if places is not None else [] if row is None else [row]

    def move(self, to, own=None):
        """Follow a change of the file. `to` is a _row_map, `own` the change of this hunk."""
        self.row = None if self.row is None else to(self.row, own)
        self.declared = None if self.declared is None else to(self.declared, own)
        self.places = [to(row, own) for row in self.places]


@dataclass
class _Part:
    """A file section. `head` holds its rows above the hunks. A section without any is one item."""

    path: str | None
    patch: str
    head: list
    hunks: list
    items: list
    whole: bool = False
    label: Any = None
    """A line above the section that names a file, without a complete header."""


@dataclass
class _State:
    """A file of the map. `rows` and `source` keep it split while SEARCH blocks change it."""

    original: str | None
    items: list = field(default_factory=list)
    moved: bool = False
    rows: BlockFile | None = None
    source: _Source | None = None

    def __post_init__(self):
        self.text = self.original

    @property
    def text(self):
        return self.rows.text if self.rows else self._text

    @text.setter
    def text(self, text):
        self._text, self.rows, self.source = text, None, None


@dataclass(eq=False)
class _Change:
    """A changed part of a file. `end` is exclusive, `added` the number of rows that replace it."""

    start: int
    end: int
    added: int
    ops: list = field(default_factory=list)
    item: _Item | None = None
    drifted: bool = False


class _Texts:
    """The file map, which has to hold text wherever the patch looks."""

    def __init__(self, files):
        self.files = files

    def get(self, path):
        if path not in self.files:
            return None
        text = self.files[path]
        if not isinstance(text, str):
            raise TypeError(f"Patchling expects file contents as strings. {path!r} is {type(text).__name__}")
        return text


def apply_partial(diff_text: str, files: Mapping[str, str], *, accept: Iterable[str] | None = None) -> PartialResult:
    """Apply each hunk of a diff or model reply that fits, and report on every one.

    It works offline and never changes `files`. A hunk that could go to several
    places is refused. `accept` lists the methods besides `exact` that may place a
    hunk: `whitespace`, `names`, `context` and `line_number`. The default is the
    first three. Raise TypeError for arguments of the wrong type and ValueError for
    an unknown method.
    """
    check_arguments("apply_partial", diff_text, files)
    if isinstance(accept, str):
        raise TypeError("apply_partial: accept must be a collection of method names")
    accepted = {"exact", *(METHODS[:4] if accept is None else accept)}
    if not accepted.issubset(METHODS):
        raise ValueError(f"apply_partial: accept must hold only {', '.join(METHODS)}")
    texts = _Texts(files)
    only = next(iter(files)) if len(files) == 1 else None
    try:
        sections, form, cut_off, loose = read_reply(diff_text, texts, only is not None)
    except PatchError:
        items = [_loose_item(edit.path, edit.text) for edit in loose_edits(diff_text.removeprefix("\ufeff"), texts)]
        for item in items or [_Item(None, diff_text)]:
            item.refuse("unreadable_reply")
            items = items or [item]
        return PartialResult(dict(files), _number(items), diff_text)

    ambiguous = set()
    for named, patch, error, bare, _ in sections if form == "unified" else ():
        if named is not None and not error and not bare:
            try:
                check_header_target(named, [patch], texts)
            except PatchError:
                ambiguous.add(named)
    states: dict[str, _State] = {}

    def state_of(path):
        if path not in states:
            states[path] = _State(texts.get(path))
        return states[path]

    # No edit outside the patch is applied, but its line numbers follow the others.
    beside = []
    for above, edit, follows in loose:
        if edit.path is None and only is not None and follows not in (None, only):
            # With one file, an edit without a name would be read as an edit of it.
            edit.path, edit.head = follows, [f"`{follows}`"]
        item = _loose_item(edit.path, edit.text)
        item.refuse("outside_fence")
        if edit.path is not None and texts.get(edit.path) is not None:
            state_of(edit.path).items.append(item)
        beside.append((above, edit, item))
    parts = []
    for at, (named, patch, error, bare, label) in enumerate(sections):
        # A hunk without a header belongs to the only file, unless a line above it names another one.
        target = named
        if named is None:
            target = error.path if error else only if label is None or label.name == only else None
        path = target
        if target is None and label and label.name != "/dev/null":
            path = label.name
        last = at == len(sections) - 1 and cut_off
        if form == "blocks":
            part = _Part(path, patch, [], [], [_Item(path, patch if named is None else patch[patch.index("\n") + 1:])], True)
        else:
            part = _split_section(path, patch, bare, form == "envelope", label)
            part.whole = not part.hunks or not bare and _file_operation(patch) is not None
        part.label = label if named is None else None
        parts.append(part)
        reason = ("unsupported_section" if error else "no_file_header" if target is None
                  else "unsafe_path" if _unsafe(path, files) else "ambiguous_path" if path in ambiguous
                  else "cut_off" if last and part.whole else None)
        if reason:
            for item in part.items:
                item.refuse(reason)
            part.whole = part.whole or bool(error)
            continue
        state = state_of(path)
        if form == "blocks":
            placed = _apply_block(state, patch, part.items[0], accepted)
        elif part.whole:
            placed = _apply_whole(state, part, patch)
        else:
            placed = _apply_hunks(state, part, patch, accepted, part.items[-1] if last else None, named is None and not label)
        if placed is None:  # The whole file is new.
            for item in state.items:
                item.row, item.places = None, []
        elif placed:
            to = _row_map(placed)
            for item in state.items:
                item.move(to)
        state.items += part.items

    result = dict(files)
    for path, state in states.items():
        if state.text is not None:
            result[path] = state.text
            continue
        result.pop(path, None)
        for item in state.items:
            item.row = None
    return PartialResult(result, _number(_in_order(parts, beside)), _refused_patch(parts, beside, form))


def _unsafe(path, files):
    try:
        check_memory_path(path, files)
    except PatchError:
        return True
    return False


def _declared_row(header):
    match = header and _HUNK_HEADER_RE.match(_plain_header(header) or "")
    return _hunk_offset(match) if match and match[1] is not None and int(match[1]) < 2**53 else None


def _number(items):
    def line(row):
        return None if row is None else row + 1

    counts: dict[str | None, int] = {}
    for item in items:
        report = item.report
        counts[report.path] = report.index = counts.get(report.path, 0) + 1
        report.line, report.declared = line(item.row), line(item.declared)
        report.places = [line(row) for row in item.places]
    return [item.report for item in items]


def _in_order(parts, beside):
    """An edit outside the patch goes before the hunk or block that follows it in the reply."""
    found, beside = [], list(beside)
    above = 0
    for part in parts:
        counted = [bool(item.header) and item.header.startswith("@@") for item in part.items]
        for item, is_hunk in zip(part.items, counted):
            while beside and beside[0][0] <= above:
                found.append(beside.pop(0)[2])
            found.append(item)
            above += is_hunk or not any(counted)
    return found + [item for *_, item in beside]


def _loose_item(path, text):
    if not text.startswith("@@"):
        return _Item(path, text)
    header, *body = text.split("\n")
    return _Item(path, text, header, body)


def _split_section(path, patch, bare, envelope, label):
    """Split a section into its header lines and its hunks.

    Changed rows above the first header line are a hunk as well.
    """
    lines = _content_lines(patch, _literal_cr(patch))
    first = next((i for i, line in enumerate(lines) if re.match(r"[ \t]*@@", line)), len(lines))
    pair = next((i for i in range(first) if header_pair(lines[:first], i)), None)
    start = int(label is not None) if bare else first if pair is None else pair + 2
    if pair is None and not bare and first < len(lines) and patch.startswith("*** "):
        start = 1
    # A misspelled header such as "++++ b/x" or a mail signature is no changed row.
    if not any(re.match(r"[-+]" if bare else r"\+(?!\+)|-(?!-)", row) for row in lines[start:first]):
        start = first
    starts = [*([start] if start < first else []),
              *(i for i, line in enumerate(lines) if i == first or i > first and line.startswith("@@"))]
    items = []
    for at, stop in zip(starts, [*starts[1:], len(lines)]):
        header = None if at < first else lines[at].removesuffix("\r")
        body = _without_blank_tail(header, lines[at + (header is not None):stop])
        items.append(_Item(path, "\n".join([*([] if header is None else [header]), *body]), header, body))
    # The parser adds this line to a Git deletion without hunks.
    added = lines[0].startswith("diff --git ") and lines[1:2] == ["+++ /dev/null"]
    shown = [lines[0], *lines[2:]] if added else lines
    part = _Part(path, "\n".join(lines), lines[:start], items, items or [_Item(path, "\n".join(shown))])
    if envelope and not bare and not patch.startswith("***"):
        # Show an Add or Delete File as it stands in the reply, not as the section that it was translated to.
        directive = f"*** {'Add' if _file_operation(patch) == 'create' else 'Delete'} File: {path}"
        body = part.items[0].body
        part.items = [_Item(path, "\n".join([directive, *body]), None, body)]
    return part


def _without_blank_tail(header, rows):
    """Empty rows below a hunk separate it from the next one, unless its header counts them."""
    match = header and _HUNK_HEADER_RE.match(header.strip(BLANK))
    wanted = int(match[2] or 1) if match and match[1] is not None else 0
    end = len(rows)
    while end and rows[end - 1] == "":
        end -= 1
    old = sum(not row.startswith(("+", "\\")) and row.rstrip(BLANK) != _END_OF_FILE for row in rows[:end])
    return rows[:max(end, min(len(rows), end + wanted - old))]


def _plain_header(header):
    """The header in a form that can be read. Any text that is no line number is a label. None for an impossible number."""
    text = header.strip(BLANK)
    for line in (text, text + " @@"):
        match = _HUNK_HEADER_RE.match(line)
        if line == "@@" or match:
            return None if match and re.search("[0-9]{16}", match[0]) else line
    label = text[2:].removesuffix("@@").strip(BLANK)
    return "@@" if label in ("", "...", "\u2026") else "@@ @@ " + label


def _is_counted(item):
    """Exact counts show that a hunk is complete, although the reply stops after it."""
    match = item.header and _HUNK_HEADER_RE.match(item.header)

    def count(marker):
        return sum(not row.startswith((marker, "\\")) for row in item.body)

    return bool(match and match[1] is not None and match[3] is not None
                and count("+") == int(match[2] or 1) and count("-") == int(match[4] or 1))


def _read_hunk(item, git):
    line = "@@" if item.header is None else _plain_header(item.header)
    rows = [row for row in item.body if row.rstrip(BLANK) != "\\"]
    hunks = read_hunks([line, *rows], True, git) if line else None
    if not hunks or hunks is _AMBIGUOUS or hunks[0].truncated:
        return None
    hunk = hunks[0]
    drop_restated_row(hunk.ops, hunk.new_count)
    return hunk._replace(new_count=None)


def _row_map(placed):
    """Return a function that tells the row in the new text for a row of the old one.

    `placed` is in file order. Its second argument is the change of the hunk that begins at that row.
    """
    shifts = list(accumulate((change.added - (change.end - change.start) for change in placed), initial=0))
    starts = [change.start for change in placed]

    def to(row, own=None):
        low = bisect_left(starts, row)
        if low and placed[low - 1].end > row:
            above = placed[low - 1]
            return above.start + shifts[low - 1] + min(row - above.start, max(above.added - 1, 0))
        while low < len(placed) and placed[low].end == row and placed[low] is not own:
            low += 1  # Insertions above the row
        return row + shifts[low]

    return to


def _apply_whole(state, part, patch):
    """Create, delete or check a file as one operation. Return None if it has a new text, or else no change."""
    text = state.text
    for item in part.items:
        item.declared = None
    try:
        outcome = _check_file_operation(text, patch)
        # A header pair alone is an edit without its hunks. Git writes one only with metadata.
        if not part.hunks and _file_operation(patch) is None and not patch.startswith("diff --git "):
            for item in part.items:
                item.refuse("no_hunk")
            return []
        updated = outcome[1] if outcome else _apply_unified(
            text or "", re.sub(r"(\r\n|\r|\n)\1\Z", r"\1", patch), exact_positions=False)
        if updated is None and not outcome:
            raise PatchError("The hunk cannot be read")
    except PatchError as exc:
        for item in part.items:
            item.refuse(exc.code if exc.code in _REASONS else "malformed_hunk")
        return []
    status = "already_there" if updated == text else "applied"
    row = 0
    for item in part.items:
        item.settle(status, None if updated is None or not part.hunks else row)
        if status == "applied":
            item.report.method = "exact"
        row += sum(line.startswith("+") for line in item.body)
    state.text = updated
    return None if status == "applied" else []


def _apply_hunks(state, part, patch, accepted, cut_off, headerless):
    items = part.items
    git = _indexed(patch)
    for item in items:
        item.hunk = None if item is cut_off and not _is_counted(item) else _read_hunk(item, git)
    if state.text is None and any(not item.hunk or not item.hunk.ops or any(op[0] != "add" for op in item.hunk.ops)
                                  for item in items):
        for item in items:
            item.refuse("missing_file")
        return []
    source, mark = state.text or "", ""
    if source.startswith("\ufeff") and not any(row[1:].startswith("\ufeff") for item in items for row in item.body):
        mark, source = source[0], source[1:]
    # Chats and editors drop each CR from a Git patch. Then its rows cannot fit a CRLF file literally.
    literal = _literal_cr(patch) and ("\r" in patch or "\r" in source and framing(source) is None)
    site = _Sites(source, literal, git)
    placed: list[_Change] = []
    own: dict[int, _Change] = {}  # The change that each hunk made, or repeats
    floor, highest = 0, -1
    for item in items:
        hunk = item.hunk
        if not hunk or not hunk.ops:
            item.refuse("cut_off" if item is cut_off else "malformed_hunk")
            continue
        bare = hunk.label is not None
        item.declared = None if bare else hunk.hint
        old, new = ([op[1:] for op in hunk.ops if op[0] != other] for other in ("add", "del"))
        if old == new:
            # Without a change, a row that lacks its marker may be a lost one.
            if any(row and row[0] not in "-+ \\" and row.rstrip(BLANK) != _END_OF_FILE for row in item.body):
                item.refuse("malformed_hunk")
                item.hunk = None
                continue
            reason = site.lacks([op for op in hunk.ops if op[0] != "add"], placed)
            if reason:
                item.refuse(reason)
            else:
                item.settle("already_there", None)
            continue
        # A reply can repeat a hunk. With the same line number, it means the same place.
        twin = None if bare else next((change for change in placed if change.item.hunk.label is None
                                       and change.item.hunk.hint == hunk.hint and change.item.hunk.ops == hunk.ops), None)
        if twin:
            item.settle("already_there", twin.item.row, twin.item.places)
            own[id(item)] = twin
            continue
        if headerless and not old:
            item.report.path = None  # They may belong to a new file.
            item.refuse("no_file_header")
            continue
        # Once a hunk for this file is missing, the numbers of a later section are off.
        numbered = not bare and not state.moved
        found = site.place(hunk if numbered or bare else hunk._replace(label=""),
                           0 if numbered and hunk.hint < highest else floor)
        if numbered:
            highest = max(highest, hunk.hint)
        twin = None
        if isinstance(found, _Place) and found.ops is not None:
            twin, reason = _conflict(placed, found)
            if reason:
                found = _Refusal(reason, () if reason == "overlapping_hunk" else found.places)
        if isinstance(found, _Refusal):
            item.refuse(found.reason, found.places)
            continue
        if twin or found.ops is None:
            item.settle("already_there", found.row, found.places if twin else None)
            own[id(item)] = twin
            continue
        needs = [method for method in METHODS if method in found.needs]
        item.report.method = needs[-1]
        if not accepted.issuperset(needs):
            item.refuse("not_accepted", found.places)
            continue
        item.settle("applied", found.row, found.places)
        item.report.names = found.names
        added = sum(op[0] != "del" for op in found.ops)
        own[id(item)] = change = _Change(found.start, found.end, added, found.ops, item, found.drifted)
        placed.append(change)
        floor = max(floor, found.end)
    # An insertion goes above a change that starts at the same row.
    placed.sort(key=lambda change: (change.start, change.end))
    if placed:
        text = _replay_hunks(source, [_Hunk(change.start, change.ops) for change in placed], literal)
        # A drifted hunk does not say how the file ends.
        if site.unterminated and any(change.drifted and change.end == len(site.lines) for change in placed):
            text = re.sub(r"\n\Z" if literal else r"(?:\r\n|[\r\n])\Z", "", text)
        state.text = mark + text
        to = _row_map(placed)
        for item in items:
            item.move(to, own.get(id(item)))
    state.moved = state.moved or any(
        item.refused and (not item.hunk or sum((op[0] == "add") - (op[0] == "del") for op in item.hunk.ops))
        for item in items)
    return placed


@dataclass
class _Refusal:
    reason: str
    places: Iterable[int] = ()


@dataclass
class _Place:
    """The one place of a hunk. Without `ops` its result is already there."""

    row: int
    places: list = field(default_factory=list)
    start: int = 0
    end: int = 0
    ops: list | None = None
    needs: set = field(default_factory=set)
    names: list = field(default_factory=list)
    drifted: bool = False


def _conflict(placed, site):
    """Compare the place of a hunk with the changes of the earlier ones.

    Return the change that it repeats and the reason why it cannot be applied, or None.
    """
    def added(ops):
        return [text for kind, text, _ in ops if kind == "add"]

    def holds(rows, part):
        return any(map(_has_text, part)) and any(rows[i:i + len(part)] == part for i in range(len(rows)))

    for other in placed:
        if site.start > other.end or other.start > site.end:
            continue
        if (site.start, site.end, site.ops) == (other.start, other.end, other.ops):
            return other, None
        if site.start < other.end and other.start < site.end:
            return None, "overlapping_hunk"
        # Next to each other, an insertion can repeat lines of the other change.
        now, before = added(site.ops), added(other.ops)
        if site.start == site.end and holds(before, now) or other.start == other.end and holds(now, before):
            return None, "maybe_already_there"
    return None, None


class _Sites:
    """Find the place of each hunk of one section in the original file."""

    def __init__(self, source, literal, git):
        self.anchored = _Source(source, literal, git)
        self.lines = self.anchored.lines
        self.index = _Index(self.lines)
        self.unterminated = self.anchored.unterminated

    def missing(self, ops):
        """Say why the old rows are nowhere in the file."""
        decision = Decision("", ops, {}, label="")
        self.anchored.diagnose(decision, [op for op in ops if op[0] != "add"])
        reason = decision.record["reason"]
        return "no_anchor" if reason == "ambiguous_match" else reason

    def lacks(self, old, placed):
        """A hunk that changes nothing is there if the file has its rows. Otherwise say why it is not."""
        block = [text for _, text, _ in old]
        places = list(self.index.raw.blocks(block))
        if not places:
            return self.missing(old)
        changed = all(any(row < other.end and other.start < row + len(block) for other in placed) for row in places)
        return "overlapping_hunk" if changed else None

    def place(self, hunk, floor):
        """Hunks are in order, so a place after the last change, `floor`, wins over equal ones above it."""
        index, ops = self.index, hunk.ops
        old = [op for op in ops if op[0] != "add"]
        if not old:
            return self._insertion(hunk)
        exact = list(index.raw.blocks([text for _, text, _ in old]))
        refusal = None
        for cursor in dict.fromkeys((0, floor)):
            start, reason = locate_block(index, hunk, cursor, self.unterminated)
            if start is not None:
                try:
                    _refuse_repeated(index, ops, start)
                except PatchError:
                    return _Refusal("maybe_already_there", exact)
                return self._placed(_Place(start, exact, needs={"exact"}), ops, start)
            refusal = refusal or reason
            if reason != "ambiguous":
                break
        if refusal == "ambiguous":
            return _Refusal("ambiguous_match", exact)
        if refusal == "label_mismatch":
            return _Refusal("label_mismatch", exact)

        decision = Decision("", ops, {}, label=hunk.label, at_end=hunk.at_end)
        hits, post, _ = self.anchored.sites(decision, 0)
        if len(hits) + len(post) > 1:
            return _Refusal("ambiguous_match", [start for start, _ in [*hits, *post]])
        if post:
            # Brackets and blank rows stand next to each other in many places.
            if any(kind != "del" and _has_text(text) for kind, text, _ in ops):
                return _Place(post[0][0])
            return _Refusal("maybe_already_there", [post[0][0]])
        if hits:
            start, aligned = hits[0]
            return self._placed(_Place(start, [start], needs={"context"}), aligned, start)

        # Without exact rows it is unknown which line an end-of-file marker belongs to.
        if not any(no_newline for _, _, no_newline in ops):
            try:
                site = place_drifted(index, hunk, floor)
            except PatchError as exc:
                if exc.reason != _ALREADY_THERE:
                    raise
                return _Refusal("maybe_already_there")
            if site is UNCLEAR:
                return _Refusal("unclear_names")
            if site is not None:
                first = next(k for k, op in enumerate(ops) if op[0] != "context")
                row = site.rows[0] if site.rows[0] is not None else max(0, site.start - first)
                return _Place(row, [max(0, at - site.start + row) for at in site.places], site.start, site.end, site.ops,
                              _drift_methods(ops, site, self.lines), site.names, True)
        copies = drift_copies(index, hunk, floor)
        if copies:
            return _Refusal("ambiguous_match", copies)
        return _Refusal(self.missing(ops))

    def _insertion(self, hunk):
        """Without old rows only an empty file, its end or a line number can locate an insertion."""
        lines, ops, bare = self.lines, hunk.ops, hunk.label is not None
        if hunk.hint > len(lines) + 1 or lines and bare and not hunk.at_end:
            return _Refusal("no_anchor")
        row = len(lines) if lines and bare else min(hunk.hint, len(lines))
        added = [text for _, text, _ in ops]
        if any(map(_has_text, added)) and added in (lines[row:row + len(ops)], lines[max(0, row - len(ops)):row]):
            return _Refusal("maybe_already_there", [row])
        return self._placed(_Place(row, [row], needs={"line_number" if lines and not bare else "exact"}), ops, row)

    def _placed(self, place, ops, start):
        """Two hunks can share context rows, so only the changed part is written."""
        place.start, place.end = changed_rows(ops, start, start + sum(op[0] != "add" for op in ops))
        changed = [k for k, op in enumerate(ops) if op[0] != "context"]
        drops = _drops_newline(ops, self.unterminated)
        place.ops = [[kind, text, no_newline and (kind != "add" or drops)]
                     for kind, text, no_newline in ops[changed[0]:changed[-1] + 1]]
        return place


def _drift_methods(ops, site, lines):
    """What a drifted hunk had to overlook."""
    needs = {"exact"}

    def plain(text):
        return re.sub("[ \t]+", " ", _edit_body(text))

    def shape(text):
        return _IDENT_RE.sub("\0", text)

    # The tier that ignores context does not look for rows that differ only in whitespace.
    rows = list(site.rows)
    for step in (1, -1):
        for k in range(1, len(ops)) if step > 0 else range(len(ops) - 2, -1, -1):
            if ops[k][0] != "context" or rows[k] is not None or rows[k - step] is None:
                continue
            row = rows[k - step] + (-1 if step < 0 else ops[k - step][0] != "add")
            if 0 <= row < len(lines) and plain(lines[row]) == plain(ops[k][1]):
                rows[k] = row
    following = None
    for (kind, text, _), row in zip(ops, rows):
        if kind == "add":
            continue
        if row is None or following is not None and row != following:
            needs.add("context")
        if row is None:
            continue
        following, line = row + 1, lines[row]
        if line == text:
            continue
        if plain(line) == plain(text):
            needs.add("whitespace")
        elif shape(plain(line)) == shape(plain(text)):
            needs.add("names")
            if shape(line) != shape(text):
                needs.add("whitespace")
        else:
            needs.add("context")
    if site.names:
        needs.add("names")
    return needs


def _holds_diff(patch):
    """Whether a whole-file block holds a diff, although its file is none. The patch has a path, a fence and rows."""
    path, fence, *text = _split_lines(patch)
    rows = [row for row in text[:-1] if row.strip(BLANK)]
    if not rows or re.search(r"\.(?:diff|patch|rej)`$", path, re.I):
        return False
    return (re.match(r"[`~]+[ \t]*(?:diff|patch)[ \t]*$", fence) and any(row[0] in "-+@" for row in rows)
            or rows[0].startswith("@@") or starts_patch(rows, 0)
            or all(row[0] in "-+ \\@" for row in rows)
            and any(row[0] == "-" and below[0] == "+" for row, below in zip(rows, rows[1:])))


def _apply_block(state, patch, item, accepted):
    """Apply one whole-file or SEARCH/REPLACE block. Return the changes, or None if the whole file is new."""
    edit = read_edit_blocks(patch, single_file=True)[0]

    def is_accepted(method, places=()):
        item.report.method = method
        if method not in accepted:
            item.refuse("not_accepted", places)
        return method in accepted

    if not edit.search:
        text = state.text
        if text == edit.replacement:
            item.settle("already_there", 0)
        elif edit.search is not None and text:
            item.refuse("already_exists")
        elif edit.search is None and _holds_diff(patch):
            item.refuse("unsupported_section")
        elif text and _elides_file(text, [edit]):
            item.refuse("elided_file")
        elif is_accepted("exact"):
            item.settle("applied", 0)
            state.text = edit.replacement
            return None
        return []
    if state.rows is None:
        if state.text is None:
            item.refuse("missing_file")
            return []
        state.rows = BlockFile(state.text)
    lines, added = state.rows.lines, _split_lines(edit.replacement)
    try:
        start, replacement = _locate(lines, edit.search, added)
    except PatchError as exc:
        # The next block that fits nowhere needs the same source, if the file stays as it is.
        state.source = source = state.source or _Source(state.text, False, True)
        decision = Decision("", _block_ops(edit.search, added), {}, label="")
        _, post, _ = source.sites(decision, 0)
        if exc.code == "ambiguous":
            exact = list(_copies(lines, edit.search))
            item.refuse("ambiguous_match", exact or _copies(
                [line.strip(" \t") for line in lines], [line.strip(" \t") for line in edit.search]))
        elif len(post) == 1 and not any(map(_has_text, added)):
            item.refuse("maybe_already_there", [post[0][0]])
        elif len(post) == 1:
            item.settle("already_there", post[0][0])
        else:
            source.diagnose(decision, [op for op in decision.ops if op[0] != "add"])
            reason = decision.record["reason"]
            item.refuse("no_anchor" if reason == "ambiguous_match" else reason)
        return []
    end = start + len(edit.search)
    old, count = lines[start:end], len(replacement)
    ops = _block_ops(old, replacement)
    if all(kind == "context" for kind, _, _ in ops):
        item.settle("already_there", start)
        return []
    # Only the rows around the place can repeat the result.
    top = max(0, start - count)
    if repeated(_Rows(lines[top:end + count]), ops, start - top):
        item.refuse("maybe_already_there", [start])
        return []
    if not is_accepted("exact" if old == edit.search else "whitespace", [start]):
        return []
    item.settle("applied", start)
    state.rows.replace(start, replacement, len(edit.search))
    state.source = None
    first, last = changed_rows(ops, start, end)
    return [_Change(first, last, last - first + count - len(edit.search))]


def _block_ops(search, replacement):
    """The rows that a block quotes only to find its place are context."""
    least = min(len(search), len(replacement))
    top = next((i for i in range(least) if search[i] != replacement[i]), least)
    bottom = next((i for i in range(least - top) if search[-1 - i] != replacement[-1 - i]), least - top)
    runs = (("context", search[:top]), ("del", search[top:len(search) - bottom]),
            ("add", replacement[top:len(replacement) - bottom]), ("context", search[len(search) - bottom:]))
    return [[kind, text, False] for kind, rows in runs for text in rows]


def _refused_patch(parts, beside, form):
    """Write the refused hunks for the returned files.

    Those without a file come first, where no header claims them, and then those with
    only a label.
    """
    envelope = form == "envelope"
    unnamed, labelled, named = [], [], []
    shifts: dict[str | None, int] = {}

    def write(path, item):
        text, shifts[path] = _write_hunk(item, shifts.get(path, 0))
        return text

    for part in parts:
        path, patch, label = part.path, part.patch, part.label
        refused = [item for item in part.items if item.refused and item.report.path == path]
        unnamed += [item.report.text for item in part.items if item.report.path != path]
        if not refused:
            continue
        if form == "blocks" and not patch.startswith("`"):  # A block whose file is not in its own text
            named.append(f"`{path}`\n{patch}" if label is None or label.name == path else f"{label.line}\n{patch}")
            continue
        translated = envelope and not patch.startswith("*** ")
        if part.whole and not translated:
            named.append(patch)
            continue
        texts = [row for item in part.items for row in item.body] if part.whole else [write(path, item) for item in refused]
        if path is None or part.head and not envelope:
            header = part.head
        elif envelope:
            directive = {"create": "Add", "delete": "Delete"}.get(_file_operation(patch) if part.whole else None, "Update")
            header = [f"*** {directive} File: {path}"]
        else:
            header = [f"--- {_header_name('a/' + path)}", f"+++ {_header_name('b/' + path)}"]
        (unnamed if not header else labelled if label else named).append("\n".join([*header, *texts]))
    for _, edit, item in beside:
        header = [f"*** Update File: {edit.path}"] if envelope and edit.complete and item.header is not None else edit.head
        text = edit.text if item.header is None else write(edit.path, item)
        (named if edit.complete else labelled if header else unnamed).append("\n".join([*header, text]))
    cut_off = bool(parts) and parts[-1].items[-1].report.reason == "cut_off"
    if envelope and named:
        named = ["*** Begin Patch", *named, *([] if cut_off else ["*** End Patch"])]
    patch = "".join(text if text.endswith("\n") else text + "\n" for text in [*unnamed, *labelled, *named])
    # An edit that was cut off must not look complete. An open fence tells so.
    return "```diff\n" + patch if cut_off and _looks_complete(patch) else patch


def _looks_complete(patch):
    try:
        return not read_reply(patch, {}, True)[2]
    except PatchError:
        return False  # Nobody can apply it as it is.


def _header_name(path):
    """Git quotes a path that a header line could not hold as it is."""
    if not re.search(r'["\\\x00-\x1f\x7f]|^[ ]|[ ]\Z', path):
        return path
    names = {"\t": "t", "\n": "n", "\r": "r", '"': '"', "\\": "\\"}
    return '"' + re.sub(r'["\\\x00-\x1f\x7f]', lambda c: "\\" + names.get(c[0], f"{ord(c[0]):03o}"), path) + '"'


def _write_hunk(item, shift):
    """Return the text of a refused hunk, and how many lines the refused hunks up to here add."""
    hunk, header = item.hunk, item.header
    line = "@@" if header is None else _plain_header(header) or header.strip(BLANK)
    match = _HUNK_HEADER_RE.match(line)

    def numbered(old, new):
        ranges = f"@@ -{item.declared + (old > 0)},{old} +{item.declared + shift + (new > 0)},{new} @@"
        return ranges + line[match.end():]

    if not hunk:
        text = item.report.text
        if item.declared is None or item.declared == _declared_row(header) and not shift:
            return ("@@\n" + text if header is None else text), shift
        # The counts stay as they are, since the rows do not tell them.
        old, new = (int(match[group] or 1) for group in (2, 4))
        return "\n".join([numbered(old, new), *item.body]), shift + new - old
    old, new = (sum(op[0] != other for op in hunk.ops) for other in ("add", "del"))
    if hunk.label is None:
        line = numbered(old, new)
    elif header is not None:
        line = header.strip(BLANK)
    rows = [line]
    for kind, text, no_newline in hunk.ops:
        rows.append({"add": "+", "del": "-", "context": " "}[kind] + text)
        if no_newline:
            rows.append("\\ No newline at end of file")
    return "\n".join([*rows, *([_END_OF_FILE] if hunk.at_end else [])]), shift + new - old
