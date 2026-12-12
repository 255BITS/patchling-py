"""Aider's path-labelled whole-file and SEARCH/REPLACE formats."""

from __future__ import annotations

from dataclasses import dataclass
import re


SEARCH = "<<<<<<< SEARCH"
DIVIDER = "======="
REPLACE = ">>>>>>> REPLACE"
MARKERS = {SEARCH, DIVIDER, REPLACE}
_EOL = re.compile(r"(?:\r\n|\r|\n)\Z")
_LINES = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+")
_LEGACY = re.compile(r"^(?:diff --git |a/\S+\s+b/|---?\s|@@|\*\*\* Begin Patch$)")
_FENCE = re.compile(r"(`{3,}|~{3,})([^`~]*)")


@dataclass
class EditBlock:
    path: str | None
    search: list[str] | None
    replacement: str
    patch: str


def is_parsed_edit_block(patch):
    """Grouped edit patches always begin with a quoted path."""
    return re.match(r"^`[^`\r\n]+`\n(?:<<<<<<< SEARCH(?:\r|\n)|`{3,}|~{3,})", patch) is not None


def _filename(label):
    quoted = re.fullmatch(r"`([^`\x00-\x1f]+)`", label)
    if quoted:
        return quoted[1]
    return label if re.fullmatch(r"[\w./@+\-]+", label) else None


def read_edit_blocks(text: str, single_file=False) -> list[EditBlock] | None:
    """Return None for other formats, [] for malformed edits, or blocks in order."""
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

    i = 0
    while i < len(lines):
        line = lines[i]
        # Unified hunks can contain Markdown or edit instructions as file content.
        if _LEGACY.match(line):
            return [] if edits else None
        label = _filename(lines[i - 1]) if i else None
        if i and lines[i - 1] == REPLACE and edits:
            label = edits[-1].path
        if line == SEARCH:
            if not label and not single_file:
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
        close, info = fence[1], fence[2].strip()
        end = i + 1
        while end < len(lines) and lines[end].rstrip() != close:
            end += 1
        body = i + 1
        while body < end and not lines[body].strip():
            body += 1
        # A one-word introduction (e.g. "Patch") can look like a path.
        # An explicit diff fence with patch headers takes priority unless
        # the caller deliberately quoted a whole-file destination.
        if (close == "```" and info == "diff" and body < end and _LEGACY.match(lines[body])
                and not (i and lines[i - 1].startswith("`"))):
            return [] if edits else None
        path = label
        info_parts = info.split(maxsplit=1)
        info_path = info_parts[1] if len(info_parts) == 2 else info if re.search(r"[./]", info) else ""
        if info_path:
            in_header = _filename(info_path)
            if in_header and path and path != in_header:
                return []
            path = in_header
        if not path and lines[body + 1:body + 2] == [SEARCH]:
            path = _filename(lines[body])
            if path:
                body += 1
        if path or lines[body:body + 1] == [SEARCH]:
            if end == len(lines) or (not path and not single_file):
                return []
            if lines[body:body + 1] == [SEARCH]:
                while body < end:
                    if not lines[body]:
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
        i = end + 1
    for edit in edits:
        if edit.path and (re.match(r"^(?:[/\\]|[A-Za-z]:)", edit.path)
                          or ".." in re.split(r"[/\\]", edit.path)):
            return []
    return edits or None


def _locate(lines, search, replacement):
    """Prefer exact lines, then a uniform indent change at a unique site."""
    positions = range(len(lines) - len(search) + 1)
    exact = (i for i in positions if lines[i:i + len(search)] == search)
    start = next(exact, None)
    if start is not None:
        return (start, replacement) if next(exact, None) is None else None

    anchor = next((i for i, s in enumerate(search) if s.rstrip(" \t")), None)
    if anchor is None:
        return None
    nonblank = [s for s in search + replacement if s.rstrip(" \t")]
    base = re.match(r"[ \t]*", nonblank[0])[0]
    for s in nonblank:
        while not s.startswith(base):
            base = base[:-1]
    relative = [s[len(base):].rstrip(" \t") for s in search]
    found = None
    for i in positions:
        target = lines[i + anchor].rstrip(" \t")
        if not target.endswith(relative[anchor]):
            continue
        prefix = target[:len(target) - len(relative[anchor])]
        if prefix.strip(" \t"):
            continue
        if all(lines[i + j].rstrip(" \t") == (prefix + s if s else "")
               for j, s in enumerate(relative)):
            if found is not None:
                return None
            found = i, prefix
    if found is None:
        return None
    start, prefix = found
    return start, [prefix + s[len(base):] if s.rstrip(" \t") else s for s in replacement]


def apply_edit_blocks(original: str, edits: list[EditBlock]) -> str | None:
    """Apply all blocks for a single file in order, or refuse without partial edits."""
    if not edits or any(e.path != edits[0].path for e in edits):
        return None
    content = original
    for edit in edits:
        if not edit.search:
            # Empty SEARCH creates a file; it cannot clobber a populated target.
            if edit.search is not None and content:
                return None
            content = edit.replacement
            continue
        source = _LINES.findall(content)
        replacement = [s.rstrip("\r\n") for s in _LINES.findall(edit.replacement)]
        match = _locate([s.rstrip("\r\n") for s in source], edit.search, replacement)
        if match is None:
            return None
        start, replacement = match
        end = start + len(edit.search)
        ending = _EOL.search(source[start]) or re.search(r"\r\n|[\r\n]", content)
        ending = ending[0] if ending else "\n"
        terminated = _EOL.search(source[end - 1])
        body = "".join(s + (ending if j < len(replacement) - 1 or terminated else "")
                       for j, s in enumerate(replacement))
        content = "".join(source[:start]) + body + "".join(source[end:])
    return content
