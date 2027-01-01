"""Aider's path-labelled whole-file and SEARCH/REPLACE formats."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from itertools import pairwise
import re
from typing import NamedTuple

from ._errors import PatchError


SEARCH = "<<<<<<< SEARCH"
DIVIDER = "======="
REPLACE = ">>>>>>> REPLACE"
MARKERS = {SEARCH, DIVIDER, REPLACE}
# Patch syntax only treats these as spacing. Other Unicode spaces are file data.
BLANK = " \t\r\n\v\f"
_NOT_UNIQUE = "SEARCH did not identify a unique target"
_EOL = re.compile(r"(?:\r\n|\r|\n)\Z")
_LINES = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+")
_LEGACY = re.compile(r"^(?:diff --git |a/\S+\s+b/|---?\s|@@|\*\*\* Begin Patch$)")
_FENCE = re.compile(r"(`{3,}|~{3,})([^`~]*)")
_PLAIN = re.compile(r"[\w./@+\-]+")
_ROUTE = re.compile(r"[\w./@+\-\[\]()$~#=,&]+")
EXTENSION = re.compile(r"\.[0-9]*[A-Za-z][A-Za-z0-9]*\Z")
# A heading, a home directory, an alias or variable, or an attribute is not a relative path.
_NO_ROUTE = re.compile(r"#|[~$][^/]*/|(?:file|filename|name|path|src|title)=", re.I | re.A)
# Models also write -- and ++, or drop the old marker above a complete new one.
_OLD_HEADER = re.compile(r"-{2,3}[ \t\v\f]+([^\t]+)(\t?)")
_NEW_HEADER = re.compile(r"\+{2,3}[ \t\v\f]+([^\t]+)(\t?)")


def split_lines_keep_ends(text):
    """Split CR, LF and CRLF only. str.splitlines() also splits on characters that are file data."""
    return _LINES.findall(text)


@dataclass
class EditBlock:
    path: str | None
    search: list[str] | None
    replacement: str
    patch: str
    row: int
    """The line of the reply where the block starts, without the path above it."""


def is_parsed_edit_block(patch):
    """Grouped edit patches always begin with a quoted path."""
    return re.match(r"^`[^`\r\n]+`\n(?:<<<<<<< SEARCH(?:\r|\n)|`{3,}|~{3,})", patch) is not None


def framing(text):
    """The CRLF or CR that ends every line of a converted patch, or None."""
    if "\r" not in text:
        return None
    if "\n" not in text:
        return "\r"
    return "\r\n" if text.count("\r\n") == text.count("\n") == text.count("\r") else None


def header_pair(lines, i):
    """Match the two header lines of a file. A CR left by mixed framing is not part of them."""
    # Fast path: an old header starts with "--" (or the bare "a/" form handled
    # below); every other line is rejected without slicing or regex work.
    if not lines[i].removesuffix("\r").startswith(("--", "a/")):
        return None
    old, new, hunk = ([line.removesuffix("\r") for line in lines[i:i + 3]] + [""] * 3)[:3]
    if old.startswith("a/") and new.startswith("+++ b/") and hunk.startswith("@@"):
        old = "--- " + old
    pair = _OLD_HEADER.match(old), _NEW_HEADER.match(new)
    return pair if all(pair) else None


def starts_file(lines, i):
    return (lines[i].startswith("diff --git ") or lines[i].startswith("a/") and " b/" in lines[i]
            or header_pair(lines, i) is not None)


def starts_patch(lines, i):
    return lines[i].rstrip(BLANK) == "*** Begin Patch" or starts_file(lines, i)


def _holds_sample(lines):
    """Whether the patch in a fence is a sample inside another fence, as in ```python."""
    first = next((i for i in range(len(lines)) if starts_patch(lines, i)), 0)
    fence = next(filter(None, map(_FENCE.fullmatch, reversed(lines[:first]))), None)
    return fence is not None and fence[2].strip(BLANK) not in ("", "diff", "patch")


def _followed_by_edit(lines, start):
    """Would a raw patch hide a later fenced patch, SEARCH block or whole file?"""
    fence = next((i for i in range(start, len(lines)) if _FENCE.fullmatch(lines[i])), len(lines))
    return (SEARCH in lines[start:] or any(starts_patch(lines, i) for i in range(fence + 1, len(lines)))
            or _followed_by_file(lines, start))


def _followed_by_file(lines, start):
    """Would a raw patch hide a later whole file? Hunk rows above a stray fence do not name one."""
    i, previous = start, ""
    while i < len(lines):
        fence = _FENCE.fullmatch(lines[i])
        if not fence:
            if lines[i].strip(BLANK):
                previous = "" if lines[i][0] in "-+ \\@" else lines[i]
            i += 1
            continue
        if (previous and previous == lines[i - 1] and _filename(previous) or _names_file(previous)
                or _names_file(_info_target(fence[2].strip(BLANK)))):
            return True
        i = _fence_end(lines, i, fence[1]) + 1
        previous = ""
    return False


def _fence_end(lines, i, close):
    return next((j for j in range(i + 1, len(lines)) if lines[j].rstrip(BLANK) == close), len(lines))


def _filename(label):
    quoted = re.fullmatch(r"`([^`\x00-\x1f]+)`", label)
    if quoted:
        return quoted[1]
    # A route such as app/[id]/page.tsx needs an extension.
    if _PLAIN.fullmatch(label) or (
            _ROUTE.fullmatch(label) and EXTENSION.search(label) and not _NO_ROUTE.match(label)):
        return label
    return None


def _names_file(line):
    """Whether a line looks like a file name, although _filename may not accept it.

    Prose ends in a colon, or has no path with an extension.
    """
    text = re.sub(r"[`*]{1,3}\Z", "", line.strip(BLANK))
    if text.endswith(":") or text.startswith("<") or "://" in text:
        return False
    return names_path(text)


def names_path(text):
    extension = EXTENSION.search(text) is not None
    if " " in text or "\t" in text:
        return "/" in text and extension
    return "/" in text or extension


# A line that only names a file, such as `### \`g.js\``, `**File: g.js**` or `In g.js:`.
_LABEL = re.compile(
    r"(?:(?:#{1,6}|>|\*|[0-9]+[.)])[ \t]+)*(?:\*\*)?"
    r"(?:(?:and )?(?:in|file|filename|path|edit|update|patch)\b:?(?:\*\*)?:?[ \t]+)?(?:\*\*)?"
    r"(?:`([^`]+)`|([^ \t`*:]+))(?:\*\*)?(?:[ \t]*\([^()]*\))?[:,]?(?:\*\*)?", re.I | re.A)


def label_name(line, files):
    """The file that a label above an edit names, or None.

    read_edit_blocks() accepts fewer forms, since there the label selects the file to
    write. This one tells that an edit belongs to another file.
    """
    match = None if line.startswith(("-", "+", " ", "\\", "@")) else _LABEL.fullmatch(line.strip(BLANK))
    if not match:
        return None
    name = (match[2] if match[1] is None else match[1]).removeprefix("./")
    if files.get(name) is not None:
        return name
    if re.search("[\x00-\x1f]|://", name) or match[1] is None and not _ROUTE.fullmatch(name):
        return None
    return name if names_path(name) else None


def _info_target(info):
    """The path in an info string, after the language or alone."""
    parts = re.split(r"[ \t\v\f]+", info, maxsplit=1)
    return parts[1] if len(parts) == 2 else info if re.search(r"[./]", info) else ""


# A file that holds a patch can be written as a whole. Anywhere else, diff rows in a file are a mistake.
_PATCH_FILE = re.compile(r"\.(?:diff|patch|rej)\Z", re.I)


def is_patch_file(path):
    return path is not None and _PATCH_FILE.search(path) is not None


def _is_diff_info(info):
    """Whether an info string marks a diff. A path may follow."""
    return re.match(r"(?:diff|patch)(?:[ \t\v\f]|\Z)", info) is not None


def _edits_path(rows, path):
    """Whether the first header pair in the rows of a patch names this path."""
    pair = next(filter(None, (header_pair(rows, j) for j in range(len(rows)))), ())
    return any(re.sub("^[ab]/", "", side[1].rstrip(BLANK)) == path for side in pair)


# Comments, and what Git, Subversion and mails write above the first file header or hunk of a diff.
_PREAMBLE = re.compile(
    r"//|#|--|;|%|={3,}|\*\*\*|(?:Index|From|Date|Subject|Author):|(?:From|commit|diff|index|Only in) "
    r"|(?:(?:old|new|new file|deleted file) mode|(?:dis)?similarity index|(?:rename|copy) (?:from|to)) ")
# A row of a diff, or a line between two of its files.
_DIFF_ROW = re.compile(r"[-+ \\]|@@|[0-9]+\.[0-9]")


def _starts_below(rows):
    """Whether a diff begins below such lines, or fills the rest of a text.

    A program or a Markdown file goes on below a diff in it.
    """
    at = next((i for i, row in enumerate(rows) if re.match(r"@@(?:[ \t-]|\Z)", row) or starts_patch(rows, i)), None)
    if at is None or not any(row.startswith("@@") for row in rows[at:]) and rows[at].rstrip(BLANK) != "*** Begin Patch":
        return False
    return all(map(_PREAMBLE.match, rows[:at])) or all(_DIFF_ROW.match(row) or _PREAMBLE.match(row) for row in rows[at:])


def _holds_diff(info, inner):
    """Whether the text of a fence is a diff, so that it cannot be the content of a file. In a fence for diffs any text is."""
    rows = [row for row in inner if row.strip(BLANK)]
    if not rows:
        return False
    if _is_diff_info(info) or any(row.startswith("@@") for row in rows[:2]) or starts_patch(rows, 0) or _starts_below(rows):
        return True
    # A list has markers as well, but with one space.
    return all(row[0] in "-+ \\@" for row in rows) and (
        any(a[0] == "-" and b[0] == "+" for a, b in pairwise(rows))
        or any(row[0] == " " for row in rows) and any(re.match(r"\+(?! [^ ])", row) for row in rows))


def writes_diff(original, edit):
    """Whether a block for a whole file would write a diff into it.

    A patch file may hold one. But if it exists and the block starts with a hunk, that
    can also be an edit of the patch file.
    """
    if edit.search:
        return False  # An empty SEARCH fills an empty file.
    rows = [row.rstrip("\r\n") for row in _LINES.findall(edit.replacement)]
    if is_patch_file(edit.path):
        return bool(original) and next((row for row in rows if row.strip(BLANK)), "").startswith("@@")
    opening = "" if edit.search is not None else (_LINES.findall(edit.patch)[1:2] or [""])[0]
    fence = _FENCE.fullmatch(opening.rstrip("\r\n"))
    return _holds_diff(fence[2].strip(BLANK) if fence else "", rows)


class FencedPatch(NamedTuple):
    """A patch in a reply, from the line `row` up to `end`. `path` is the file that the fence itself names."""

    text: str
    framing: str | None
    open: bool
    row: int = 0
    end: int = 0
    path: str | None = None


def read_edit_blocks(text: str, single_file=False, *, patches=None, complete=False,
                     fences=None) -> list[EditBlock] | None:
    """Return None for other formats, [] for malformed edits, or blocks in order.

    Callers check the paths. Anchored ones pass a list to collect unified
    patches with their framing. Then nothing with an unclear target is ignored, and different
    edit formats cannot be mixed. `complete` tells that the text cannot be cut off.
    `fences` collects the lines that open a fence with a diff below a path line, or an
    uncommon one. The value is the path if backticks or the info string set it apart from prose.
    """
    anchored = patches is not None
    if SEARCH not in text and "```" not in text and "~~~" not in text:
        return None
    source = _LINES.findall(text)
    lines = [s.rstrip("\r\n") for s in source]
    edits = []

    def read_search(path, start, limit):
        pos = start + 1
        while pos < limit and lines[pos] not in MARKERS:
            pos += 1
        if pos >= limit or lines[pos] != DIVIDER:
            return -1
        divider = pos
        pos += 1
        while pos < limit and lines[pos] not in MARKERS:
            pos += 1
        if pos >= limit or lines[pos] != REPLACE:
            return -1
        label = f"`{path}`\n" if path is not None else ""
        edits.append(EditBlock(path, lines[start + 1:divider], "".join(source[divider + 1:pos]),
                               label + "".join(source[start:pos + 1]), start))
        return pos + 1

    i = blanks = 0
    unlabelled = False
    misnamed = False  # An ignored fence may have a target.
    fenced = False  # A diff fence for the legacy parser.
    while i < len(lines):
        line = lines[i]
        # Unified hunks can contain Markdown or edit instructions as file content.
        if anchored and (starts_patch(lines, i) or line.startswith("@@")):
            if edits or patches or misnamed or _followed_by_edit(lines, i + 1):
                return []
            patches.append(FencedPatch("".join(source[i:]), framing(text), True, i, len(lines)))
            return None
        if not anchored and _LEGACY.match(line):
            return [] if edits or misnamed or not single_file and _followed_by_file(lines, i + 1) else None
        above = lines[i - 1] if i else ""
        label = _filename(above)
        inherited = edits[-1].path if edits and lines[i - blanks - 1] == REPLACE else None
        previous = lines[i - blanks - 1] if i > blanks else ""
        blanks = 0 if line.strip(BLANK) else blanks + 1
        if line == SEARCH and not fenced:
            label = inherited or label
            if patches or not label and not single_file:
                return []
            i = read_search(label, i, len(lines))
            if i < 0:
                return []
            continue
        if line in MARKERS and not fenced:
            return []
        fence = _FENCE.fullmatch(line)
        if not fence:
            i += 1
            continue
        close, info = fence[1], fence[2].strip(BLANK)
        end = _fence_end(lines, i, close)
        body = i + 1
        while body < end and not lines[body].strip(BLANK):
            body += 1
        quoted = label and above.startswith("`")
        # Some agents put the path after the language, or use a path as the info string.
        info_path = _info_target(info)
        in_header = _filename(info_path) if info_path and "=" not in info_path else None
        target = in_header or label
        named = info in ("diff", "patch") and not quoted
        inner = lines[i + 1:end]
        # A single word or filename above a fenced diff is often introductory
        # text. Writing the entire patch into that file would discard its source.
        # So would it with any other file, unless an explicit path names a patch file.
        first, explicit = lines[body:end], target if quoted or in_header else None
        if _is_diff_info(info):
            starts_diff = any(starts_patch(inner, j) or row.startswith("@@") for j, row in enumerate(inner))
        else:
            starts_diff = bool(first) and (first[0].startswith("@@") or starts_patch(first, 0))
        labelled = target and starts_diff and (not is_patch_file(target) or _edits_path(inner, target))
        holds_patch = labelled or (named or not info and not quoted and not _PLAIN.fullmatch(above)) and any(
            starts_patch(inner, j) or named and row.startswith("@@") for j, row in enumerate(inner))
        if holds_patch or (not anchored and close == "```" and info == "diff" and body < end
                           and _LEGACY.match(lines[body]) and not above.startswith("`")):
            # The reply stopped inside an open fence, so rows may be lost.
            if edits or not complete and end == len(lines) or anchored and _holds_sample(inner):
                return []
            if labelled and label and in_header and label != in_header:
                return []
            if anchored:
                patch = "".join(source[i + 1:end])
                patches.append(FencedPatch(patch, framing(patch), False, i, end + 1, explicit))
            if fences is not None and (labelled or close != "```"):
                fences[i] = explicit
            fenced = not anchored
            i = end + 1
            continue
        if anchored and (patches or named and label):
            return []
        path = label
        if info_path:
            if (in_header or anchored) and path and path != in_header:
                return []
            path = in_header
        if not path and lines[body + 1:body + 2] == [SEARCH]:
            path = _filename(lines[body])
            if path:
                body += 1
        # An edit's own filename covers further SEARCH blocks. It must never
        # turn a following code sample into the whole file.
        if not path and lines[body:body + 1] == [SEARCH]:
            path = inherited
        if path or lines[body:body + 1] == [SEARCH]:
            if end == len(lines) or (not path and not single_file):
                return []
            if lines[body:body + 1] == [SEARCH]:
                while body < end:
                    if not lines[body].strip(BLANK):
                        body += 1
                        continue
                    if lines[body] != SEARCH:
                        return []
                    body = read_search(path, body, end)
                    if body < 0:
                        return []
            else:
                edits.append(EditBlock(path, None, "".join(source[i + 1:end]),
                                       f"`{path}`\n" + "".join(source[i:end + 1]), i))
        elif edits:
            return []  # Often the rest of a file that holds a fence itself.
        else:  # Only an example without an edit is harmless.
            unlabelled = unlabelled or SEARCH in lines[body:end]
            misnamed = misnamed or bool(label) or _names_file(previous) or _names_file(info_path)
        i = end + 1
    if unlabelled or misnamed and (edits or fenced or patches):
        return []
    if fenced:
        return [] if edits else None
    return edits if edits or anchored and not patches else None


_COMMENT = re.compile(r"//|#|--|;|%|/\*|\*|<!--|\{/\*|\(\*")
_BARE_ELLIPSIS = re.compile(r"(?:\.{3}|\u2026)[ \t\r\n]*")
# `# ... and then retry` continues the sentence of an earlier comment.
_ELLIPSIS = re.compile(r"(?:\.{3}|\u2026)(?![A-Za-z0-9_$\[{])(?![ \t]+(?:and|or|but|then|so|to)\b)", re.I | re.A)
_ELISION = frozenset("""
    the rest remainder remaining of this your file code class function functions method methods
    content contents lines component script style styles html css template module page section import imports
    test tests implementation logic is are remain remains stay stays keep unchanged unmodified untouched
    same as before here omitted for brevity existing previous other and
""".split())
_TELLING = re.compile(
    r"\.{3}|\u2026|\b(?:rest|remainder|unchanged|unmodified|untouched|same|omitted|existing)\b", re.I | re.A)


def _is_elision(row):
    """A comment in place of code, such as `// ... existing code ...` or `# rest of the file unchanged`.

    A bare ellipsis counts only at the left margin. Further in, it is a statement in Python.
    """
    if _BARE_ELLIPSIS.fullmatch(row):
        return True
    line = row.strip(BLANK)
    if not _COMMENT.match(line):
        return False
    body = line.lstrip("-/#;%*<!{( \t")
    if _ELLIPSIS.match(body):
        return True
    words = re.findall("[A-Za-z]+", body)
    return (len(words) > 1 and all(word.lower() in _ELISION for word in words)
            and _TELLING.search(body) is not None)


def _elides_file(original, edits):
    """Whether a whole-file block stands for more than it holds.

    A comment that the file already has is no evidence.
    """
    found = {row.strip(BLANK) for edit in edits if edit.search is None
             for row in _LINES.findall(edit.replacement) if _is_elision(row)}
    return bool(found) and not found.issubset(row.strip(BLANK) for row in _LINES.findall(original))


def _copies(lines, search):
    """Yield each start of a nonempty block, in order."""
    offset = 0
    if len(set(search)) < len(search) and lines.count(search[0]) * len(search) > 8 * len(lines):
        # A common first row starts many long comparisons. Look for the rarest row.
        counts = Counter(lines)
        offset = min(range(len(search)), key=lambda i: counts[search[i]])
    i = offset
    last = len(lines) - len(search) + offset
    while i <= last:
        try:
            i = lines.index(search[offset], i, last + 1)
        except ValueError:
            return
        if lines[i - offset:i - offset + len(search)] == search:
            yield i - offset
        i += 1


def _locate(lines, search, replacement):
    """Prefer exact lines, then a uniform indent change at a unique site."""
    exact = _copies(lines, search)
    start = next(exact, None)
    if start is not None:
        if next(exact, None) is not None:
            raise PatchError(_NOT_UNIQUE, "ambiguous")
        return start, replacement

    anchor = next((i for i, s in enumerate(search) if s.rstrip(" \t")), None)
    if anchor is None:
        raise PatchError(_NOT_UNIQUE, "no_match")
    nonblank = [s for s in search + replacement if s.rstrip(" \t")]
    base = re.match(r"[ \t]*", nonblank[0])[0]
    for s in nonblank:
        while not s.startswith(base):
            base = base[:-1]
    relative = [s[len(base):].rstrip(" \t") for s in search]
    found = None
    for i in _copies([s.strip(" \t") for s in lines], [s.strip(" \t") for s in search]):
        target = lines[i + anchor].rstrip(" \t")
        if not target.endswith(relative[anchor]):
            continue
        prefix = target[:len(target) - len(relative[anchor])]
        if prefix.strip(" \t"):
            continue
        if all(lines[i + j].rstrip(" \t") == (prefix + s if s else "")
               for j, s in enumerate(relative)):
            if found is not None:
                raise PatchError(_NOT_UNIQUE, "ambiguous")
            found = i, prefix
    if found is None:
        raise PatchError(_NOT_UNIQUE, "no_match")
    start, prefix = found
    return start, [prefix + s[len(base):] if s.rstrip(" \t") else s for s in replacement]


def apply_edit_blocks(original: str, edits: list[EditBlock]) -> str | None:
    """Apply all blocks for a single file in order, or refuse without partial edits."""
    try:
        return replay_edit_blocks(original, edits)
    except PatchError:
        return None


def replay_edit_blocks(original: str | None, edits: list[EditBlock]) -> str:
    """Apply all blocks for a single file in order. Raise PatchError on the first refusal."""
    if not edits or any(e.path != edits[0].path for e in edits):
        raise PatchError("Expected edit blocks for a single file")
    if original and _elides_file(original, edits):
        raise PatchError("The whole-file block leaves out part of the file")
    file = BlockFile(original or "")
    missing = original is None
    for edit in edits:
        if not edit.search:
            # Empty SEARCH creates a file; it cannot clobber a populated target.
            if edit.search is not None and file.lines:
                raise PatchError(_NOT_UNIQUE, "already_exists")
            file.split(edit.replacement)
            missing = False
            continue
        if missing:
            raise PatchError(_NOT_UNIQUE, "missing_file")
        file.replace(*_locate(file.lines, edit.search, split_lines(edit.replacement)), len(edit.search))
    return file.text


def split_lines(text):
    return [line.rstrip("\r\n") for line in _LINES.findall(text)]


class BlockFile:
    """A file that stays split across its blocks. Splitting a large file for each one is slow."""

    def __init__(self, text):
        self.split(text)

    def split(self, text):
        self.source = _LINES.findall(text)
        self.lines = [s.rstrip("\r\n") for s in self.source]

    @property
    def text(self):
        return "".join(self.source)

    def replace(self, start, replacement, count):
        source, end = self.source, start + count
        ending = _EOL.search(source[start]) or _EOL.search(source[0])
        ending = ending[0] if ending else "\n"
        body = [s + ending for s in replacement]
        if body and not _EOL.search(source[end - 1]):
            body[-1] = replacement[-1]
            if not body[-1]:  # An empty last row without a terminator is no row.
                body.pop()
                replacement = replacement[:-1]
        source[start:end] = body
        self.lines[start:end] = replacement
        if any(a.endswith("\r") and b == "\n" for a, b in pairwise(source[max(0, start - 1):start + len(body) + 1])):
            self.split(self.text)  # Two rows now meet in one CRLF.
