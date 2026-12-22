"""Aider's path-labelled whole-file and SEARCH/REPLACE formats."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from itertools import pairwise
import re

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
# Models also write -- and ++, or drop the old marker above a complete new one.
_OLD_HEADER = re.compile(r"-{2,3}[ \t\v\f]+([^\t]+)(\t?)")
_NEW_HEADER = re.compile(r"\+{2,3}[ \t\v\f]+([^\t]+)(\t?)")


@dataclass
class EditBlock:
    path: str | None
    search: list[str] | None
    replacement: str
    patch: str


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


def _followed_by_edit(lines, start):
    """Would a raw patch hide a later fenced patch or SEARCH block?"""
    fence = next((i for i in range(start, len(lines)) if _FENCE.fullmatch(lines[i])), len(lines))
    return SEARCH in lines[start:] or any(starts_patch(lines, i) for i in range(fence + 1, len(lines)))


def _filename(label):
    quoted = re.fullmatch(r"`([^`\x00-\x1f]+)`", label)
    if quoted:
        return quoted[1]
    return label if re.fullmatch(r"[\w./@+\-]+", label) else None


def read_edit_blocks(text: str, single_file=False, *, patches=None) -> list[EditBlock] | None:
    """Return None for other formats, [] for malformed edits, or blocks in order.

    Callers check the paths. Anchored ones pass a list to collect unified
    patches with their framing. Then nothing with an unclear target is ignored, and different
    edit formats cannot be mixed.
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
                               label + "".join(source[start:pos + 1])))
        return pos + 1

    i = blanks = 0
    unlabelled = False
    while i < len(lines):
        line = lines[i]
        # Unified hunks can contain Markdown or edit instructions as file content.
        if anchored and (starts_patch(lines, i) or line.startswith("@@")):
            if edits or patches or _followed_by_edit(lines, i + 1):
                return []
            patches.append(("".join(source[i:]), framing(text)))
            return None
        if not anchored and _LEGACY.match(line):
            return [] if edits else None
        label = _filename(lines[i - 1]) if i else None
        inherited = edits[-1].path if edits and lines[i - blanks - 1] == REPLACE else None
        blanks = 0 if line.strip(BLANK) else blanks + 1
        if line == SEARCH:
            label = inherited or label
            if patches or not label and not single_file:
                return []
            i = read_search(label, i, len(lines))
            if i < 0:
                return []
            continue
        if line in MARKERS:
            return []
        fence = _FENCE.fullmatch(line)
        if not fence:
            i += 1
            continue
        close, info = fence[1], fence[2].strip(BLANK)
        end = i + 1
        while end < len(lines) and lines[end].rstrip(BLANK) != close:
            end += 1
        body = i + 1
        while body < end and not lines[body].strip(BLANK):
            body += 1
        if anchored:
            quoted = label and lines[i - 1].startswith("`")
            named = info in ("diff", "patch") and not quoted
            inner = lines[i + 1:end]
            if (named or not info and not label) and any(
                    starts_patch(inner, j) or named and row.startswith("@@") for j, row in enumerate(inner)):
                if edits:
                    return []
                patch = "".join(source[i + 1:end])
                patches.append((patch, framing(patch)))
                i = end + 1
                continue
            if patches or named and label:
                return []
        # A one-word introduction (e.g. "Patch") can look like a path.
        # An explicit diff fence with patch headers takes priority unless
        # the caller deliberately quoted a whole-file destination.
        if (not anchored and close == "```" and info == "diff" and body < end and _LEGACY.match(lines[body])
                and not (i and lines[i - 1].startswith("`"))):
            return [] if edits else None
        path = label
        info_parts = re.split(r"[ \t\v\f]+", info, maxsplit=1)
        info_path = info_parts[1] if len(info_parts) == 2 else info if re.search(r"[./]", info) else ""
        if info_path:
            in_header = _filename(info_path)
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
        if not path and edits and anchored:
            return []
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
                                       f"`{path}`\n" + "".join(source[i:end + 1])))
        elif SEARCH in lines[body:end]:
            unlabelled = True  # Only an example without an edit is harmless.
        i = end + 1
    if unlabelled:
        return []
    return edits if edits or anchored and not patches else None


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
    # Keep the split rows between blocks. Splitting a large file for each one is slow.
    source = _LINES.findall(original or "")
    lines = [s.rstrip("\r\n") for s in source]
    missing = original is None
    for edit in edits:
        if not edit.search:
            # Empty SEARCH creates a file; it cannot clobber a populated target.
            if edit.search is not None and source:
                raise PatchError(_NOT_UNIQUE, "already_exists")
            source = _LINES.findall(edit.replacement)
            lines = [s.rstrip("\r\n") for s in source]
            missing = False
            continue
        if missing:
            raise PatchError(_NOT_UNIQUE, "missing_file")
        replacement = [s.rstrip("\r\n") for s in _LINES.findall(edit.replacement)]
        start, replacement = _locate(lines, edit.search, replacement)
        end = start + len(edit.search)
        ending = _EOL.search(source[start]) or _EOL.search(source[0])
        ending = ending[0] if ending else "\n"
        body = [s + ending for s in replacement]
        if body and not _EOL.search(source[end - 1]):
            body[-1] = replacement[-1]
            if not body[-1]:  # An empty last row without a terminator is no row.
                body.pop()
                replacement = replacement[:-1]
        source[start:end] = body
        lines[start:end] = replacement
        if any(a.endswith("\r") and b == "\n" for a, b in pairwise(source[max(0, start - 1):start + len(body) + 1])):
            # Two rows now meet in one CRLF.
            source = _LINES.findall("".join(source))
            lines = [s.rstrip("\r\n") for s in source]
    return "".join(source)
