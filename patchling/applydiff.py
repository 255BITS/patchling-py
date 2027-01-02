"""
Module: applydiff

Contains the function to apply unified git diffs to files on disk.
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from functools import cache, cached_property
from heapq import merge
from itertools import groupby, islice
from operator import add
from pathlib import Path
from typing import Any, NamedTuple
import codecs
import difflib
import errno
import logging
import math
import os
import re
import stat
from collections import Counter, defaultdict

from ._diagnostics import diagnostic_logger
from ._errors import PatchError, UnsafePathError
from .editblocks import (
    _FENCE, BLANK, DIVIDER, EXTENSION, REPLACE, SEARCH, FencedPatch, _info_target, apply_edit_blocks, framing as _framing, header_pair,
    is_parsed_edit_block, is_patch_file, label_name, names_path, read_edit_blocks, replay_edit_blocks, starts_file,
    starts_patch, writes_diff,
)

# Same separators as extractDiffBlocks in 255BITS/patchling (src/text.js).
# str.splitlines() also splits on vertical tab and unicode separators, which
# would diverge from that reference.
_LINE_BREAK = re.compile(r"\r\n|\r|\n")
_LF_HEADER = re.compile(r"(?:\A|(?<=[\r\n]))(?:diff --git |--- |@@|\*\*\* Begin Patch)[^\r\n]*\n")
_GIT_INDEX = re.compile(r"index [0-9a-f]+\.\.[0-9a-f]+(?: [0-7]+)?")
_DELETE_HEADER = re.compile(r"\+{2,3}[ \t\v\f]+/dev/null(?:\t.*|[ \r\v\f]*)")
_CREATE_HEADER = re.compile(r"-{2,3}[ \t\v\f]+/dev/null(?:\t.*|[ \r\v\f]*)|new file mode [0-7]+")
# Symbolic links and submodules. Their hunks do not describe file text.
_SPECIAL_MODE = re.compile(r"(?:(?:old|new|new file|deleted file) mode|index [^ ]+) 1[26]0000[ \t]*")
# Models often invent the hashes. Only _GIT_INDEX makes a section literal.
_GIT_METADATA = re.compile(r"(?:old|new|new file|deleted file) mode [0-7]+|(?:(?:dis)?similarity )?index .*")
_METADATA_NAME = re.compile(r"(?:(?:old|new|new file|deleted file) mode|(?:(?:dis)?similarity )?index) ")
_MODE_OPERATION = re.compile(r"(new|deleted) file mode [0-7]+\Z")
_UNSUPPORTED = ("rename from ", "rename to ", "copy from ", "copy to ", "GIT binary patch", "Binary files ")
_TIMESTAMP = re.compile(r"\t([0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.0+)? ([+-][0-9]{4})[ \t]*$")
_VERSION = re.compile(r"[0-9]+\.[0-9]+")
_END_OF_FILE = "*** End of File"


def _split_lines(text):
    """Split CR, LF and CRLF only, as splitLines does in JS."""
    parts = _LINE_BREAK.split(text) if "\r" in text else text.split("\n")
    if parts[-1] == "":
        parts.pop()
    return parts


def _indexed(patch):
    """A Git index line vouches for a section's counts and bytes. Ignore one inside a hunk."""
    for line in patch.split("\n" if "\n" in patch else "\r"):
        if line.startswith("@@"):
            return False
        if _GIT_INDEX.fullmatch(line.removesuffix("\r")):
            return True
    return False


def _has_hunk(patch):
    return any(re.match(r"[ \t]*@@", line) for line in _content_lines(patch, _literal_cr(patch)))


def _has_rows(patch, prefixes=(" ", "+", "-")):
    lines = _split_lines(patch)
    hunk = next((i for i, line in enumerate(lines) if re.match(r"[ \t]*@@", line)), len(lines))
    return any(line.startswith(prefixes) for line in lines[hunk:])


def _literal_cr(patch):
    # Unless the whole patch was converted, CR bytes in its rows are file data.
    # Even without CR in the patch, an indexed insertion can add an LF
    # between two CRLF lines. Do not inherit an adjacent CR in that case.
    return _framing(patch) is None if "\r" in patch else _indexed(patch)


def _reads_cr(patch, original):
    """Whether the line endings in the rows of a patch for this file are data.

    If every line of the file ends the same way, they say nothing, in whatever mixture a model
    or an editor left them. But they are data if Git wrote the patch and its old rows still end
    like the file, or if a hunk removes a row and adds it again with another ending.
    """
    if not _literal_cr(patch):
        return False
    framing = (_framing(original) if "\r" in original else "\n" if "\n" in original else None) if original else None
    if framing is None or re.search(r"\r(?!\n)", patch):
        return True
    has_cr = "\r" in patch
    if framing == "\r":
        return has_cr
    rows = _content_lines(patch, True)
    body = rows[next((i for i, row in enumerate(rows) if re.match(r"[ \t]*@@", row)), len(rows) - 1):]
    old = [row for row in body if row.startswith(("-", " "))]
    if not has_cr:
        return not old  # Chats and editors drop each CR from a Git patch. Without an old row, nothing shows it.
    return _changes_endings(body) or bool(old) and _indexed(patch) and all(
        row.endswith("\r") == (framing == "\r\n") for row in old)


def _changes_endings(rows):
    removed: set[str] = set()
    added: set[str] = set()
    for row in rows:
        text = row[1:]
        other = text[:-1] if text.endswith("\r") else text + "\r"
        if row.startswith("@@"):
            removed, added = set(), set()
        elif row.startswith("-"):
            removed.add(text)
            if other in added:
                return True
        elif row.startswith("+"):
            added.add(text)
            if other in removed:
                return True
    return False


def _content_lines(text, literal_cr):
    if not literal_cr:
        return _split_lines(text)
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    return lines


def extract_diff_blocks(text: str | None) -> list[str]:
    """Extract the bodies of all ```diff fenced code blocks from text.

    Mirrors extractDiffBlocks in the JS sibling repo (255BITS/patchling,
    src/text.js):

    - Only a fence whose language is exactly ``diff`` opens a block. ``diffx``,
      ``python``, and a bare fence are ignored.
    - Prose outside those fences is ignored, and every matching block is
      returned in document order.
    - The captured body keeps the newline that precedes the closing fence.
    - An unterminated block is force-closed so a trailing fence is optional.
    """
    if not text:
        return []

    blocks = []
    in_block = False
    current = []

    def flush():
        # Mirror the JS Markdown tool parser: keep the newline that precedes
        # the closing fence. An empty block is an empty string, not a newline.
        blocks.append("\n".join(current) + "\n" if current else "")

    # Keep CR bytes in Git payload lines when the patch itself uses LF.
    literal_cr = "\r" in text and _LF_HEADER.search(text)
    lines = text.split("\n") if literal_cr else _LINE_BREAK.split(text)
    for line in lines:
        stripped = line.strip(_JS_BLANK)
        if not in_block:
            if stripped.startswith("```") and stripped[3:].strip(_JS_BLANK) == "diff":
                in_block = True
                indent = line[:line.index("```")]
                current = []
            continue
        # A space-prefixed Markdown fence inside a hunk is source context.
        if line.rstrip(_JS_BLANK) in ("```", indent + "```"):
            flush()
            in_block = False
            current = []
            continue
        current.append(line)

    if in_block:
        flush()
    return blocks


class Label(NamedTuple):
    """A line that names a file, although it is no complete header."""

    name: str
    line: str


class Part(NamedTuple):
    """One file section of a reply.

    Only a caller that reports on each hunk gets the `error` of a section that
    cannot be used. `bare` marks hunks without a complete header, as in an Update
    File. `label` is a line above them that names a file all the same.
    """

    path: str | None
    patch: str
    error: PatchError | None = None
    bare: bool = False
    label: Label | None = None


@dataclass
class Salvage:
    """What a caller that reports on each hunk gets in place of an error.

    `files` has the files that a label can name. Without another name, a hunk belongs to the
    file `only`. `cut_off` tells that rows can be
    missing at the end, `fenced` that the patch is the content of fences. `outside`
    collects the text that belongs to no section, with the number of edits above it.
    """

    files: Any
    only: str | None = None
    cut_off: bool = False
    fenced: bool = False
    outside: list[list] = field(default_factory=list)


def _prefer_fenced_diff_blocks(diff_text, complete=False, salvage=None, labelled=()):
    """Use ```diff fence bodies when present; otherwise keep the raw diff.

    Multiple fences are joined the same way the JS callLlmForDiff path joins
    extractDiffBlocks() results, with a newline between blocks. Each block
    already ends in a newline, so adjacent blocks stay separated by a blank
    line and remain valid unified diffs.
    """
    # A raw patch can contain a Markdown diff fence as ordinary hunk context.
    # So can the commit message in front of one.
    # A model may drop the marker above "a/x", but "a/x" alone is a label.
    if re.match(r"(?:diff --git |a/[^\r\n]*(?: b/|(?:\r\n|\r|\n)\+\+\+ )|---?[ \t\r\n\v\f]|@@|\*\*\* Begin Patch)",
                diff_text.lstrip(BLANK)):
        return diff_text
    header = re.compile(r"(?:\A|(?<=[\r\n]))(?:diff --git |--- [^\r\n]*(?:\r\n|\r|\n)\+\+\+ |\*\*\* Begin Patch[ \t\v\f]*(?=[\r\n]|\Z))")
    first = header.search(diff_text)
    if first:
        fence = re.search(r"(?:\A|(?<=[\r\n]))[ \t]*```[^\r\n]*", diff_text)
        # A fence at column 0 is not a hunk row. It still overrides a raw sketch.
        if fence and first.start() < fence.start() and not re.match(r"```[ \t]*diff\b", fence[0]):
            return diff_text
    text, rest, unclosed, around = _label_patch_fences(diff_text, salvage, labelled)
    # With mixed line endings, a CR inside a row is data. This row outside the fences says so.
    mixed = salvage is not None and "\r" in diff_text and _framing(diff_text) is None
    blocks = extract_diff_blocks("@@\n" + text if mixed else text)
    if not blocks or first and not any(header.search(b) or re.search(r"(?:\A|(?<=[\r\n]))@@", b) for b in blocks):
        return diff_text
    if unclosed and not complete and salvage is None:
        raise PatchError("Unclosed diff fence")
    outside = next((i for i, line in enumerate(rest) if line == SEARCH or _starts_patch(rest, i)), None)
    if outside is not None and (rest[outside].startswith(("<", "*"))
                                or salvage is None and any(line.startswith("@@") for line in rest[outside:])):
        raise PatchError("Edits outside the diff fences")
    if salvage is not None:
        salvage.cut_off, salvage.fenced, salvage.outside = unclosed, True, around
    return (_framing(diff_text) or "\n").join(blocks)


def _starts_patch(lines, i):
    return (lines[i].startswith("diff --git ") or lines[i].rstrip(BLANK) == "*** Begin Patch"
            or header_pair(lines, i) is not None)


def _count_edits(lines):
    """The number of edits in one section. Without a hunk, it is one edit."""
    return sum(line.startswith("@@") for line in lines) or 1


_OPENS_PATCH = re.compile(r"(?:`{4,}|~{3,})[ \t]*(?:diff|patch)(?:[ \t]|\Z)")


def _label_patch_fences(text, salvage=None, labelled=()):
    """Models also wrap a patch in a bare or ```patch fence. Label these like ```diff fences.

    `labelled` holds the rows of the fences below a path whose text is a diff, in any language.
    Also return the lines below the first of them which belong to none, whether the
    last one is never closed, and the text around all of them (see Salvage.outside).
    """
    eol = "\r" if salvage is not None and "\n" not in text else "\n"
    lines = text.split(eol)
    rest = []
    outside = [[0, []]]
    current = salvage and salvage.only  # The file of the last fence
    indent, run, opener = None, "```", ""
    found = other = False
    start = above = 0
    for i, line in enumerate(lines):
        fence = line.strip(BLANK)
        info = fence[3:].strip(BLANK) if fence.startswith("```") else None
        if indent is not None:
            if salvage is not None and (_is_header_line(line) or line[:1] not in ("-", "+", " ", "@")):
                current = _loose_name(line, salvage.files) or current
            if line.rstrip(BLANK) in (run, indent + run):
                if run != "```":
                    lines[i] = "```"
                indent = None
                above += _count_edits(lines[start:i])
            continue
        body = next((j for j in range(i + 1, len(lines)) if lines[j].strip(BLANK)), i)
        below = body > i and _starts_patch(lines, body)
        opened = _FENCE.fullmatch(line.rstrip(BLANK)) if i in labelled or _OPENS_PATCH.match(fence) or (
            salvage is not None and re.match(r"```(?:diff|patch)[ \t]+[^ \t]", fence)) else None
        # Without the last condition, the line that closes the fence could pass for a row of a Markdown file.
        if opened or info == "diff" or not other and (
                info in ("", "patch") and below or info == "patch" and _hunk_inside(lines, i + 1)
                or salvage is not None and info is not None and "`" not in info and body > i
                and (below or lines[body].strip(BLANK).startswith("@@"))
                and (fence in ("```", opener) or _last_label(outside[-1][1], salvage.files)
                     or _names_target(outside[-1][1], lines, body))):
            run = opened[1] if opened else "```"
            opener = fence
            indent = line[:line.index(run)]
            lines[i] = indent + "```diff"
            # Keep a label that names the file of a hunk without a header.
            named = salvage is None or below or _loose_name(next((row for row in lines[i + 1:] if row.strip(BLANK)), ""), salvage.files)
            label = None
            if not named:
                text = outside[-1][1]
                in_header = _fence_name(line.rstrip(BLANK), salvage.files)
                if in_header:
                    label = Label(in_header, f"`{in_header}`")
                else:
                    label = _label_above(text, current, salvage.files)
            if label:
                current = label.name
                lines[i] += eol + label.line
                # Nothing else has this name, so the line is no edit of its own.
                row = next((j for j in reversed(range(len(text))) if text[j] == label.line), None)
                if row is not None and not any(below.strip(BLANK) for below in text[row + 1:]):
                    del text[row:]
            outside.append([0, []])
            found, other, start = True, False, i
            continue
        outside[-1][0] = above
        outside[-1][1].append(line)
        if info is not None:
            other = not other or fence != "```"
        if found:
            rest.append(line.rstrip(BLANK))
    return eol.join(lines), rest, indent is not None, outside


def _hunk_inside(lines, start):
    """A ```patch fence can also hold a hunk without a file header, like a ```diff fence."""
    rows = (line.strip(BLANK) for line in lines[start:])
    return next((row for row in rows if row.startswith(("@@", "```"))), "").startswith("@@")


# One half of a header pair, or a line of another format that names the file.
_LONE_HEADER = re.compile(r"(?:---|\+\+\+|(Index:|\*\*\* (?:Add|Delete|Update) File:))[ \t]+([^\t]+)")
_DELETES = "*** Delete File:"


def _loose_name(line, files):
    """The file that a line names, although it is no complete header, or None."""
    match = _LONE_HEADER.match(line)
    if not match:
        return label_name(line, files)
    try:
        name = _git_name(match[2].rstrip(BLANK))
    except PatchError:
        return None
    plain = name[2:] if re.match("[ab]/.", name) else name
    known = files.get(name) is not None
    if match[1] or name == "/dev/null" or known and (plain == name or files.get(plain) is None):
        return name
    # "--- old" can also be a removed comment, or a line between two paragraphs.
    return plain if plain != name or known or names_path(name) else None


def _fence_name(line, files):
    """The file that the info string of a fence names."""
    fence = _FENCE.fullmatch(line)
    return label_name(_info_target(fence[2].strip(BLANK)), files) if fence else None


def _without_examples(lines):
    """The text between two patches without the closed code fences in it.

    A name in an example or in the output of a command says nothing about the next hunk.
    """
    kept = []
    i = 0
    while i < len(lines):
        fence = _FENCE.fullmatch(lines[i].rstrip(BLANK))
        end = fence and next((j for j in range(i + 1, len(lines)) if lines[j].rstrip(BLANK) == fence[1]), None)
        if not end:
            kept.append(lines[i])
        i = (end or i) + 1
    return kept


def _names_target(above, lines, i):
    """Whether the text above a fence has the path in the file header that the fence starts with."""
    pair = header_pair(lines, i)
    if pair:
        path = _attempt(_unified_target, *pair, None)
    else:
        path = (_attempt(_git_target, lines[i].rstrip(BLANK)) or [None])[0]
    return bool(path) and any(path in line for line in _without_examples(above))


def _last_label(lines, files):
    for line in reversed(_without_examples(lines)):
        name = _loose_name(line, files)
        if name:
            return Label(name, line)
    return None


# Stands above such a hunk. No file has this name.
_UNCLEAR = "*** Update File: /dev/null"


def _file_words(line):
    """The words of a sentence that could be names of files, and whether each is in backticks."""
    for match in re.finditer(r"""`([^`]+)`|[^ \t`*"'(),:;<>{}|=!?\u2013\u2014]+""", line):
        word = match[1]
        if word is None:
            word = re.sub(r"\A[\[_~]+(.+?)[\]_~]+\Z", r"\1", re.sub(r"\.+\Z", "", match[0]))
            word = word if "]" in word else word.lstrip("[") or word
            word = word if "[" in word else word.rstrip("]") or word
        yield word.removeprefix("./"), match[1] is not None


def _is_known(word, quoted, files):
    """Whether a word names a file of the map. A capital tells Makefile from an ordinary word."""
    return files.get(word) is not None and (
        quoted or names_path(word) or len(word) > 1 and re.search("[A-Z]", word) is not None)


def _speaks_of(line, path, files):
    """Whether a sentence speaks of the file `path`, as in "Now `g.js`:".

    False means that it speaks only of other files, and None that it speaks of none.
    """
    line = line.strip(BLANK)
    if path and " " in path and path in line:
        return True

    def ending(name):
        match = re.search(r"\.[A-Za-z0-9]+\Z", name)
        return match and match[0]

    found = None
    for word, quoted in _file_words(line):
        known = _is_known(word, quoted, files)
        # People shorten a path.
        if word == path or not known and path is not None and path.endswith("/" + word) and names_path(word):
            return True
        marked = quoted or line.endswith(":")
        if known or names_path(word) and "//" not in word and (
                marked or EXTENSION.search(word) if "/" in word
                # Node.js is no file.
                else path is not None and ending(word) == ending(path) and (marked or not re.match("[A-Z]", word))):
            found = False
    return found


def _label_above(lines, current, files):
    """The label above a hunk, or None.

    If a sentence below it speaks of another file, or of another one than `current`
    without a label, the hunk may not belong to that file. But it is not certain that it
    belongs to the other one.
    """
    label = _last_label(lines, files)
    path = label.name if label else current
    for line in reversed(_without_examples(lines)):
        if label and line == label.line:
            break
        same = _speaks_of(line, path, files)
        if same is False:
            return Label("/dev/null", _UNCLEAR)
        if same:
            break
    return label


def _loose_end(lines, i, files=None):
    """The end of the hunk rows from `i` on, without blank rows below them. With `files`, a line that names one ends them."""
    start = i
    while (i < len(lines) and (not lines[i] or lines[i][0] in "-+ \\" or lines[i].rstrip(BLANK) == _END_OF_FILE)
           and not header_pair(lines, i)
           and not (files is not None and _is_header_line(lines[i]) and _loose_name(lines[i], files))):
        i += 1
    while i > start and not lines[i - 1].strip(BLANK):
        i -= 1
    return i


def _is_changed(line):
    return line.startswith(("-", "+"))


def _starts_rows(lines, i, certain):
    """In prose, a row with a - or + can be an item of a list. A removed row above an added one is an edit."""
    return _is_changed(lines[i]) and (
        certain or lines[i][0] == "-" and i + 1 < len(lines) and lines[i + 1].startswith("+"))


def _is_item(line):
    """Whether a row can be an item of a list."""
    return re.match("[-+] [^ ]", line) is not None


def _changes_rows(rows):
    """Rows below a label can also only add or only remove lines. A list has a - with one space, and no context rows.

    Git writes --- and a list of files below a commit message.
    """
    stat = next((i for i, row in enumerate(rows[:-1])
                 if row.rstrip(BLANK) == "---" and re.match(r" .*\| +(?:[0-9]|Bin )", rows[i + 1])), None)
    rows = rows[:stat]
    return (any(row.startswith("+") or re.match(r"-(?! [^ ]|-*[ \t]*\Z)", row) for row in rows)
            or any(row.startswith("-") for row in rows) and any(re.match(" [^ ]", row) for row in rows))


def _is_header_line(line):
    """A line of a patch. Unlike a label in prose, it cannot be followed by a list."""
    return re.match(r"(?:---|\+\+\+|\*\*\*)[ \t]", line) is not None


@dataclass
class LooseEdit:
    """One edit in text without a usable structure.

    `path` is the file that the text names, and `head` the lines that name it. They
    are `complete` if they are a header that every function can read.
    """

    path: str | None
    head: list[str]
    complete: bool
    text: str


class _Scanner:
    """Find every edit in text without a usable structure, whatever its format."""

    def __init__(self, lines, files, source):
        self.lines = lines
        self.files = files
        self.source = source  # The lines as they stand in the reply
        self.edits = []
        self.path = None
        self.head = []
        self.complete = False
        self.named = -1  # The line that named the file
        self.pending = False  # No edit follows the header yet.
        self.rows = False  # Rows below this line need no @@ line.

    def add(self, start, end, head=None):
        text = "\n".join(self.source[start:end])
        self.edits.append(LooseEdit(self.path, self.head if head is None else head, self.complete, text))
        self.pending = False

    def close(self):
        if self.pending:
            self.edits.append(LooseEdit(self.path, [], self.complete, "\n".join(self.head)))
        self.pending = False

    def enter(self, path, head, row, is_header=False):
        self.close()
        self.path, self.head, self.named = path, head, row
        self.complete = self.pending = self.rows = is_header

    def unmarked(self, i):
        lines = self.lines
        return (i < len(lines) and lines[i].strip(BLANK) != "" and not lines[i].startswith(("@@", "***"))
                and lines[i] != SEARCH and not _FENCE.fullmatch(lines[i]) and not starts_file(lines, i)
                and not _loose_name(lines[i], self.files))

    def rows_end(self, i):
        """Rows in the middle can lack their markers."""
        lines = self.lines
        end = following = _loose_end(lines, i, self.files)
        while self.unmarked(following):
            following += 1
            if following < len(lines) and lines[following].startswith(("-", "+", " ", "\\")):
                following = end = _loose_end(lines, following, self.files)
        return end

    def quotes_rows(self, inner, above):
        """Whether an example without a path is an edit.

        It can show the output of a test, with a - row above a + row. It is an edit if the
        file that the text above names has the - row.
        """
        names = [*([self.path] if self.path is not None else []),
                 *(word for word, quoted in _file_words(above) if _is_known(word, quoted, self.files))]
        removed = {row[1:].strip(BLANK) for j, row in enumerate(inner) if _starts_rows(inner, j, False)} - {""}
        return bool(removed) and any(
            row.strip(BLANK) in removed for name in names for row in _split_lines(self.files.get(name) or ""))

    def scan(self):
        lines, source, files = self.lines, self.source, self.files
        fence = None
        last = -1  # The last line with text
        i = 0
        while i < len(lines):
            line, pair = lines[i], header_pair(lines, i)
            directive = re.match(r"\*\*\* (Add|Delete|Update) File:", line)
            opened = _FENCE.fullmatch(line) if fence is None else None
            end = i + 1
            if line == SEARCH:
                while end < len(lines) and lines[end - 1] != REPLACE and lines[end] != SEARCH:
                    end += 1
                self.add(i, end)
            elif pair:
                path = _attempt(_unified_target, *pair, None, False, files)
                if self.pending and self.head and _is_git_header(self.head[0]):
                    self.path = path if self.path is None else self.path
                    self.head += source[i:i + 2]
                    self.rows = True
                else:
                    self.enter(path, source[i:i + 2], i, True)
                end = i + 2
            elif _is_git_header(line):
                target = _attempt(_git_target, line)
                self.enter(target and target[0], [source[i]], i, True)
            elif self.pending and (_GIT_METADATA.fullmatch(line) or line.startswith(_UNSUPPORTED)):
                self.head.append(source[i])
            elif _is_signature(lines, i):
                self.rows = False
            elif re.match(r"[ \t]*@@", line):
                counted = _counted_hunk_end(lines, i, lambda row: _names_one_file(lines, row))
                if counted is None:
                    end = self.rows_end(end)
                else:
                    end = counted[0]
                    if end < len(lines) and lines[end].startswith(("-", "+", " ", "\\")) or self.unmarked(end):
                        end = self.rows_end(end)
                if end < len(lines) and lines[end].startswith("\\"):
                    end += 1
                self.add(i, end)
            elif line.rstrip(BLANK) in ("*** Begin Patch", "*** End Patch"):
                self.enter(None, [], i)
            elif directive:
                self.enter(_loose_name(line, files), [source[i]], i)
                if directive[1] == "Add":
                    end = self.rows_end(end)
                while directive[1] == "Delete" and end < len(lines) and lines[end].startswith("-") and not _is_signature(lines, end):
                    end += 1
                if directive[1] == "Update":
                    self.pending = self.rows = True
                else:
                    self.add(i, end, [])
            elif fence is not None and line.rstrip(BLANK) == fence:
                fence, self.rows = None, False
            elif opened:
                info = opened[2].strip(BLANK)
                while end < len(lines) and lines[end].rstrip(BLANK) != opened[1]:
                    end += 1
                inner = lines[i + 1:end]
                in_header = label_name(_info_target(info), files)
                plain = info not in ("diff", "patch") and (inner or end < len(lines)) and not any(
                    row == SEARCH or row.startswith("@@") or starts_patch(inner, j) for j, row in enumerate(inner))
                if plain and (in_header or self.path is not None and not self.complete and last == self.named):
                    if in_header:
                        self.enter(in_header, [], i)
                    end = min(end + 1, len(lines))
                    self.add(i, end)
                elif (plain and not self.pending and not any(_loose_name(row, files) for row in inner)
                      and not self.quotes_rows(inner, lines[last] if last >= 0 else "")):
                    end = min(end + 1, len(lines))
                else:
                    fence, self.rows, end = opened[1], info in ("diff", "patch"), i + 1
            else:
                name = _loose_name(line, files)
                if name:
                    self.enter(None if name == "/dev/null" else name, [source[i]], i)
                    self.rows = _is_header_line(line)
                elif line.startswith(("-", "+", " ")) if self.rows else _starts_rows(lines, i, False):
                    end = max(end, _loose_end(lines, i, files))
                    if any(map(_is_changed, lines[i:end])):
                        self.add(i, end)
                elif fence is None and self.path is not None and not self.complete and line.startswith(("-", "+", " ")):
                    end = max(end, _loose_end(lines, i, files))
                    if _changes_rows(lines[i:end]):
                        self.add(i, end)
                elif line.strip(BLANK):
                    self.rows = fence is not None and self.rows
            if line.strip(BLANK):
                last = i
            i = end
        self.close()
        return self.edits


def _attempt(check, *args, **options):
    try:
        return check(*args, **options)
    except PatchError:
        return None


def loose_edits(text, files):
    """Every edit in a reply that read_reply() refuses, or in the text beside a patch. A patch can also be indented."""
    lines = _split_lines(text)
    found = _Scanner(lines, files, lines).scan()
    indent = next(filter(None, (re.match(r"([ \t]+)(?:@@|--- |diff --git |\*\*\* Begin Patch|<<<<<<< SEARCH)", line)
                                for line in lines)), None)
    if not indent or any(edit.path is not None for edit in found):
        return found
    dedented = [line[len(indent[1]):] if line.startswith(indent[1]) else line.strip(BLANK) for line in lines]
    inner = _Scanner(dedented, files, lines).scan()
    return found if len(inner) < len(found) else inner


def _refuse_cut_off(text):
    """Refuse a text that stops in the middle of an edit.

    Counts alone do not show it, since models miscount often. But then they miss
    the same number of old and new rows, because the context is wrong. Lost
    changes make these numbers differ, or leave only context. A hunk for a new or
    empty file (`-0,0`) has no old rows to compare. A deletion has to match the
    whole file.
    """
    lines = _content_lines(text, _literal_cr(text))
    while lines and lines[-1] in ("", "\r"):  # A row with a space is context.
        lines.pop()
    if not lines:
        return
    start = next((i for i in reversed(range(len(lines))) if lines[i].startswith("@@")), 0)
    header = _HUNK_HEADER_RE.match(lines[start])
    if (not header or header[1] is None or header[3] is None
            or any(len(n or "") > 32 for n in header.groups())
            or header[2] == "0" and not int(header[1])
            or start and _DELETE_HEADER.fullmatch(lines[start - 1])):
        return
    rows, change = [row for row in lines[start + 1:] if not row.startswith("\\")], ("-", "+")
    old, new = (int(count or 1) - sum(not row.startswith(other) for row in rows)
                for count, other in ((header[2], "+"), (header[4], "-")))
    changed = any(row.startswith(change) for row in rows)
    if old >= 0 and new >= 0 and (rows[-1].startswith(change) and old != new if changed else old + new > 0):
        raise PatchError("The last hunk is cut off", reason="malformed_hunk")


def resolve_within(root: str | Path, rel_path: str | Path) -> Path:
    """Join ``rel_path`` onto ``root`` and guarantee the result stays inside it.

    Rejects absolute paths, ``..`` escapes, and symlinks that resolve outside
    ``root``. Returns the joined (unresolved) path on success.
    """
    rel = str(rel_path)
    if not rel or "\x00" in rel:
        raise UnsafePathError(f"Refusing empty/invalid path: {rel!r}", rel)
    candidate = Path(rel)
    if candidate.is_absolute() or rel.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", rel):
        raise UnsafePathError(f"Refusing absolute path: {rel!r}", rel)
    root_resolved = Path(root).resolve()
    joined = Path(root) / candidate
    resolved = joined.resolve()
    if resolved != root_resolved and root_resolved not in resolved.parents:
        raise UnsafePathError(f"Refusing path outside project root: {rel!r}", rel)
    return joined


def is_git_directory(path):
    """Does any component name Git's own directory, including its Windows aliases?"""
    return any(part.rstrip(". ").lower() in (".git", "git~1") for part in re.split(r"[/\\]", path))


def check_memory_path(path, files):
    """Refuse a returned key that a caller could not safely write to disk.

    A key already in the input map is the caller's own choice, except for
    paths into a Git directory.
    """
    parts = re.split(r"[/\\]", path)
    if (is_git_directory(path) or path not in files and (
            re.match(r"[A-Za-z]:|[/\\]", path) or ".." in parts
            or any(part in ("", ".") for part in path.split("/"))
            or any(c != "\t" and (ord(c) < 32 or ord(c) == 127) for c in path))):
        raise UnsafePathError("Unsafe patch path", path)


def check_arguments(name, diff_text, files):
    if not isinstance(diff_text, str) or not isinstance(files, Mapping):
        raise TypeError(f"{name} expects a diff string followed by a mapping of paths to text")


def check_contents(groups, files):
    """Only the files a patch names must hold text."""
    for path, _ in groups:
        if path in files and not isinstance(files[path], str):
            raise TypeError(f"Patchling expects file contents as strings. {path!r} is {type(files[path]).__name__}")


class _ProjectFiles:
    """Read a project like a file map, to interpret headers. Unusable paths are absent."""

    def __init__(self, root):
        self.root = root

    def get(self, path):
        try:
            target = resolve_within(self.root, path)
            return target.read_bytes().decode("utf-8") if target.is_file() else None
        except (OSError, RuntimeError, ValueError):
            return None


class _OnlyFile:
    """A file map for a patch that is known to describe one text."""

    def __init__(self, text):
        self.text = text

    def get(self, _path):
        return self.text


def _single_file_sections(patch, original=None):
    if not re.match(r"(?:diff --git |---?[ \t\r\n\v\f]|a/|\*\*\* Begin Patch)", patch):
        return [patch]
    groups = _patch_groups(patch, files=_OnlyFile(original), complete=True)
    if len(groups) > 1:
        raise PatchError("Expected a single-file patch")
    return groups[0][1] if groups else [patch]


def is_deletion_patch(patch: str, original: str | None = None) -> bool:
    return _file_operation(_single_file_sections(patch, original)[-1]) == "delete"


def _file_operation(patch):
    """Recognize explicit creation and deletion only in the section preamble."""
    if is_parsed_edit_block(patch):
        return None
    create = False
    for line in _content_lines(patch, _literal_cr(patch)):
        if line.startswith("@@"):
            break
        if _DELETE_HEADER.fullmatch(line):
            return "delete"
        if _CREATE_HEADER.fullmatch(line):
            create = True
    return "create" if create else None


def _is_signature(lines, i):
    """`git format-patch` ends each mail with '-- ' and the Git version."""
    return (i + 1 < len(lines) and lines[i].removesuffix("\r") == "-- "
            and _VERSION.match(lines[i + 1]) is not None)


def _check_hunkless(patch, operation, anchored=False):
    """Refuse changed rows that no @@ line places. They would be silently lost."""
    git = anchored and patch.startswith("diff --git ")
    if operation == "delete" and not git:
        return  # The deletion check wants to account for the whole file.
    lines = _content_lines(patch, _literal_cr(patch))
    hunk = next((i for i, line in enumerate(lines) if re.match(r"[ \t]*@@", line)), None)
    del lines[len(lines) if hunk is None else hunk:]
    pair = next((i for i in range(len(lines) - 1) if header_pair(lines, i)), None)
    if pair is not None:
        del lines[pair:pair + 2]
    rows = [line for line in lines if not re.match(r"diff --git |a/.* b/", line) and not _GIT_METADATA.fullmatch(line)]
    end = next((i for i in range(len(rows)) if _is_signature(rows, i)), len(rows))
    # Without a hunk Git writes only metadata. Any other line can be a lost edit.
    # The parser adds the missing header of a deletion by mode alone.
    if git and hunk is None and any(
            row.strip(BLANK) and not _METADATA_NAME.match(row)
            and (pair is not None or not _DELETE_HEADER.fullmatch(row)) for row in rows[:end]):
        raise PatchError("Unknown lines in a Git section without hunks")
    if operation == "delete":
        return
    # Above a hunk, a misspelled header such as "++++ b/x" is no lost row.
    lost = r"[-+\\]" if hunk is None else r"\+(?!\+)|-(?!-)|\\"
    if any(row.strip(BLANK) if operation == "create" and hunk is None else re.match(lost, row) for row in rows[:end]):
        raise PatchError("Expected @@ before the changed lines")


def _check_creation(patch):
    """A new file has no old rows. Text without a '+' would be lost."""
    lines = _content_lines(patch, _literal_cr(patch))
    first = next((i for i, line in enumerate(lines) if re.match(r"[ \t]*@@", line)), len(lines))
    starts = [first, *(i for i in range(first + 1, len(lines)) if lines[i].startswith("@@")), len(lines)]
    for start, end in zip(starts, starts[1:]):
        rows = [line for line in lines[start + 1:end] if line.strip(BLANK) and line.rstrip(BLANK) != _END_OF_FILE]
        if rows and not any(row.startswith("+") for row in rows):
            raise PatchError("New file without added rows")


def _replay(original, patch, exact_positions):
    """A patch that cannot be read does not match the file either."""
    return _attempt(_apply_unified, original, patch, exact_positions=exact_positions)


def _deletion_matches(original, patch, exact_positions, anchored):
    literal = _reads_cr(patch, original)
    lines = _content_lines(patch, literal)
    start = next((i for i, line in enumerate(lines) if line.startswith("@@")), None)
    if start is None:
        # Git deletes without hunks describe an empty file. Standalone
        # /dev/null headers (including Delete File directives) are explicit.
        if (patch.startswith("diff --git ")
                or any(re.fullmatch("deleted file mode [0-7]+", line) for line in lines)):
            return original == ""
        header = next((i for i, line in enumerate(lines)
                       if _DELETE_HEADER.fullmatch(line.removesuffix("\r"))), None)
        if header is None:
            raise PatchError("Missing deletion header")
        return not any(line.strip(BLANK) for line in lines[header + 1:])
    if _replay(original, patch, exact_positions) != "":
        return False
    if anchored and lines[-1].startswith("\\") and original.endswith("\n" if literal else ("\r", "\n")):
        return False
    if not _indexed(patch):
        return True
    # A real Git deletion also specifies the bytes of each terminator.
    # The general applier accepts a model's LF in place of local CRLF.
    lines = _content_lines(patch, _literal_cr(patch))
    removed = []
    for i in range(start, len(lines)):
        line = lines[i]
        if line.startswith("@@"):
            continue
        if line.startswith("-"):
            removed.append(line[1:] + "\n")
        elif line == "\\ No newline at end of file" and removed and i == len(lines) - 1:
            removed[-1] = removed[-1][:-1]
        else:
            return False
    # A converted patch lost the original terminators, but not their presence.
    return "".join(removed) == (original if _literal_cr(patch) else _LINE_BREAK.sub("\n", original))


def _check_file_operation(original, patch, *, exact_positions=False, anchored=False):
    """Return a completed deletion or replay, or None to continue applying."""
    operation = _file_operation(patch)
    if (operation != "create" and original is not None and not is_parsed_edit_block(patch) and _has_hunk(patch)
            and not _has_rows(patch, ("+", "-"))):
        parsed = _parse_hunks_detailed(patch, True, original=original)
        if parsed is None or any(hunk.truncated for hunk in parsed):
            raise PatchError("Truncated hunk")
    if operation == "delete":
        # Replaying a deletion of a missing file is harmless. If the diff
        # describes the old contents, it must account for the entire file.
        if original is not None and not _deletion_matches(original, patch, exact_positions, anchored):
            raise PatchError("Deletion does not match the complete file", "incomplete_deletion")
        return "deleted", None
    if not is_parsed_edit_block(patch):
        _check_hunkless(patch, operation)
    if operation == "create":
        _check_creation(patch)
    if not is_parsed_edit_block(patch) and not _has_hunk(patch):
        if operation is None and original is None:
            raise PatchError("Missing file", "missing_file")
        if operation is None:
            return "clean", original  # Only headers, or a change of mode.
    if (operation is None and original is None and not is_parsed_edit_block(patch)
            and (not _has_rows(patch) or _has_rows(patch, (" ", "-")))):
        raise PatchError("Missing file", "missing_file")  # Additions alone can create one.
    if operation == "create" and original:
        # Never try to resolve a creation collision with fuzzy matching or a
        # model. The only safe replay on a populated file is the same text.
        if _replay("", patch, exact_positions) != original:
            raise PatchError("Cannot create a file over different existing content", "already_exists")
        return "clean", original
    return None


def _disk_targets(project_dir, paths, *, original_files=None):
    """Check that distinct edits can be applied to distinct regular files."""
    if not os.fspath(project_dir).strip():
        raise PatchError("Empty project directory. Use '.' for the current directory.")
    targets = {}
    names = {}
    inodes = {}
    root = Path(project_dir).resolve()
    checked = set()
    for path in paths:
        try:
            target = resolve_within(project_dir, path)
            canonical = target.resolve()
            # A directory link can lead into .git under an innocent name.
            if is_git_directory(str(path)) or is_git_directory(str(canonical.relative_to(root))):
                raise UnsafePathError(f"Refusing a path inside a Git directory: {path}", str(path))
            if canonical == root or ".." in Path(path).parts or target.is_symlink():
                raise PatchError(f"Expected a regular project file: {path}")
            for parent in target.parents:
                if parent == Path(project_dir) or parent in checked:
                    break
                if parent.is_symlink() and not parent.is_dir():
                    raise PatchError(f"Cannot create {path} under broken directory link {parent}")
                checked.add(parent)
            if canonical in names:
                raise PatchError(f"Two paths name the same file: {names[canonical]} and {path}")
            names[canonical] = path
            try:
                info = target.stat()
            except FileNotFoundError:
                pass
            else:
                if not stat.S_ISREG(info.st_mode):
                    raise PatchError(f"Expected a regular project file: {path}")
                identity = (info.st_dev, info.st_ino)
                if info.st_ino and identity in inodes:
                    raise PatchError(f"Two paths name the same file: {inodes[identity]} and {path}")
                inodes[identity] = path
                if original_files is not None and str(Path(path)) not in original_files:
                    raise PatchError(f"{path} already exists outside the selected inputs. "
                                     "Include it explicitly or use --call to review the proposal.")
                if info.st_nlink > 1:
                    raise PatchError(f"{path} has multiple hard links. Make an independent copy before editing it.")
            targets[path] = target
        except (OSError, RuntimeError) as exc:
            raise PatchError(f"Cannot use {path} as a file: {exc}") from exc
    for canonical, path in names.items():
        for parent in canonical.parents:
            if parent == root:
                break
            if parent in names:
                raise PatchError(f"Cannot write both a file and its child: {names[parent]} and {path}")
    return targets


def apply_edit_files(project_dir, file_patches, *, original_files=None, check=False) -> bool:
    """Validate all SEARCH targets before writing. A failed --dumb attempt can be retried."""
    writes = []
    for path, patch in file_patches:
        target = _disk_targets(project_dir, [path], original_files=original_files)[path]
        original = target.read_bytes() if target.exists() else None
        if original_files is not None and str(Path(path)) in original_files:
            expected = original_files[str(Path(path))]
            if isinstance(expected, str):
                expected = expected.encode("utf-8")
            # SEARCH can still identify its target after an unrelated edit.
            # A whole-file replacement has no context to protect local work.
            if original != expected and any(
                edit.search is None for edit in read_edit_blocks(patch) or []
            ):
                raise PatchError("File changed since the prompt was prepared")
        try:
            updated = replay_edit_blocks(None if original is None else original.decode("utf-8"),
                                         read_edit_blocks(patch, single_file=True) or [])
        except PatchError as exc:
            raise PatchError(f"{exc} in {path}", exc.code, path) from exc
        data = updated.encode("utf-8")
        if data != original:
            writes.append((target, data))
    if check:
        return bool(writes)
    write_files(writes)
    return bool(writes)


def write_files(writes):
    """Write or delete every (target, bytes or None), or put back what was there and raise."""
    for target, data in writes:
        checked, mode = target, os.W_OK
        if data is None or not target.exists():
            checked, mode = target.parent, os.W_OK | os.X_OK
            while not checked.exists():
                checked = checked.parent
        if not os.access(checked, mode):
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(target))
    undo = []
    try:
        for target, data in writes:
            existed = target.exists()
            undo.append((target, (target.read_bytes(), target.stat().st_mode) if existed else None,
                         [parent for parent in target.parents if not parent.exists()]))
            if data is None:
                target.unlink()
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
    except BaseException as exc:
        damaged = []
        for target, before, created in reversed(undo):
            try:
                if before is None:
                    target.unlink(missing_ok=True)
                    with suppress(OSError):
                        for parent in created:
                            parent.rmdir()
                else:
                    target.write_bytes(before[0])
                    target.chmod(stat.S_IMODE(before[1]))
            except OSError:
                damaged.append(str(target))
        if damaged:
            raise OSError(f"{exc}. Could not restore: {', '.join(damaged)}") from exc
        raise


def apply_diff(project_dir: str | Path, diff_text: str) -> bool:
    """
    Applies a unified diff (as generated by git diff) to the files in project_dir
    using pure Python (without calling the external 'patch' command).

    Handles file modifications, new file creation, and file deletions.

    Returns:
        True if at least one file was modified (or deleted/created) as a result of the patch,
        False otherwise.
    """
    if not isinstance(project_dir, (str, os.PathLike)) or not isinstance(diff_text, str):
        raise TypeError("apply_diff expects a project directory followed by a diff string")
    try:
        return _apply_local(project_dir, diff_text)
    except ValueError as exc:
        diagnostic_logger(logging.getLogger(__name__)).info("%s", exc)
        return False


class LocalMatchError(PatchError):
    """An ordinary unified hunk missed the local matcher and may be repairable."""

    def __init__(self, message: str = "", path: str | None = None):
        super().__init__(message, "no_match", path)


def _apply_local(project_dir, diff_text, *, check=False, matcher=None, collect_misses=False, anchored=False) -> bool:
    """Return whether this changes files. Raise on refusal, including in check mode."""
    groups = _patch_groups(diff_text, anchored=anchored, files=_ProjectFiles(project_dir))
    if not groups:
        raise PatchError("No file patches found in diff.")
    targets = _disk_targets(project_dir, (path for path, _ in groups))
    if not collect_misses and is_parsed_edit_block(groups[0][1][0]):
        return apply_edit_files(project_dir, [(path, sections[0]) for path, sections in groups], check=check)

    # Validate all paths and hunks before writing. A model fallback must see
    # the original project and must never run after a partial write failure.
    writes = []
    originals = {}
    missed = set()
    for path, sections in groups:
        target = targets[path]
        try:
            original = target.read_bytes().decode("utf-8") if target.exists() else None
        except UnicodeDecodeError as exc:
            raise PatchError(f"Expected UTF-8 text in {path}") from exc
        updated = original
        if matcher is not None:
            originals[path] = original
        for patch in sections:
            if matcher is not None:
                match = matcher(path, updated, patch)
                if match is None:
                    if collect_misses:
                        missed.add(path)
                        continue
                    raise LocalMatchError(f"{path}: no local smart match.", path)
                _, updated = match
                continue
            try:
                operation = _check_file_operation(updated, patch, exact_positions=True)
                _, updated = operation or (None, _apply_unified(updated or "", patch, exact_positions=True))
            except PatchError as exc:
                raise PatchError(f"{path}: {exc}", exc.code, path) from exc
            if operation is None and updated is None:
                raise LocalMatchError(f"{path}: patch does not match the current file.", path)
        if updated != original:
            writes.append((target, None if updated is None else updated.encode("utf-8")))

    if missed:
        raise LocalMatchError(f"{len(missed)} file(s) could not be matched.")

    # Smart matching may spend time searching later files. Refuse a stale
    # match before the first write, including a new-file collision.
    if originals:
        _disk_targets(project_dir, originals)
        for path, original in originals.items():
            target = targets[path]
            current = target.read_bytes() if target.exists() else None
            if current != (original.encode("utf-8") if original is not None else None):
                raise PatchError(f"{path}: file changed during local matching")
    if check:
        return bool(writes)
    write_files(writes)
    return bool(writes)


def parse_diff_per_file(diff_text: str) -> list[tuple[str, str]]:
    """Parse unified diff text into individual file patches.

    Splits a multi-file diff into per-file entries for processing. Handles:
    - File creations (--- /dev/null)
    - File deletions (+++ /dev/null)
    - Standard modifications and Add, Update and Delete File envelopes

    Args:
        diff_text: Unified diff string as generated by `git diff`

    Returns:
        List of tuples (file_path, patch) where:
        - file_path: Relative path to modified file
        - patch: Full diff fragment for this file

    Raises:
        ValueError: Git names conflict, a quoted name cannot be decoded, or
            the diff requests an unsupported binary patch, rename or copy.

    Diffs wrapped in one or more ```diff code fences are extracted first,
    including when those fences are surrounded by prose. Text with no ```diff
    fence is parsed unchanged.
    """

    result = []
    groups = _patch_groups(diff_text, complete=True)
    # The result cannot say which block is unsafe. Return none of them.
    if any(is_parsed_edit_block(sections[0]) and (re.match(r"[A-Za-z]:|[/\\]", path)
                                                  or ".." in re.split(r"[/\\]", path))
           for path, sections in groups):
        return []
    for path, sections in groups:
        if len(sections) > 1:
            # Envelope sections contain only the body. Preserve their boundaries
            # when exposing one string for callers to replay directly.
            sections = [p if re.match(r"(?:diff --git |a/|---?[ \t\r\n\v\f])", p)
                        else f"--- a/{path}\n+++ b/{path}\n{p}" for p in sections]
        result.append((path, (_framing(sections[0]) or "\n").join(sections)))
    return result


def _group_sections(diffs):
    groups = defaultdict(list)
    for path, patch, *_ in diffs:
        groups[path].append(patch)
    return list(groups.items())


def _git_name(raw):
    """Decode Git's C-quoted UTF-8 paths without interpreting Python escapes."""
    if not raw or "\0" in raw:
        raise PatchError("Empty or invalid Git path")
    if not raw.startswith('"'):
        return raw
    if not re.fullmatch(r'"(?:[^"\\]|\\(?:[abtnvfr"\\]|[0-3][0-7]{2}))*"', raw):
        raise PatchError("Invalid quoted Git path")
    try:
        name = codecs.escape_decode(raw[1:-1].encode("utf-8"))[0].decode("utf-8")
    except UnicodeError as exc:
        raise PatchError("Git path must be valid UTF-8") from exc
    if not name or "\0" in name or name == "/dev/null":
        raise PatchError("Empty or invalid Git path")
    return name


def _paired_prefixes(old, new):
    """Also handle Git's diff.mnemonicPrefix, --no-index and -R forms."""
    return (old[1:2] == new[1:2] == "/" and old[2:] == new[2:] != ""
            and old[0] + new[0] in {"ab", "ba", "iw", "wi", "ci", "ic", "cw", "wc", "12", "21"})


def _is_git_header(line):
    return line.startswith("diff --git ") or line.startswith("a/") and " b/" in line


def _git_target(line):
    """Return the common target. A space need not delimit a Git filename."""
    if not _is_git_header(line):
        return None
    names = line.removeprefix("diff --git ")
    # For supported edits Git spells the same path twice, with either
    # equal-length prefixes or none. Split in the middle so a
    # directory name containing " b/" is never mistaken for the separator.
    middle = len(names) // 2
    if len(names) % 2 and names[middle] == " ":
        pair = names[:middle], names[middle + 1:]
    else:
        pair = re.split(r"[ \t\v\f]+", names.strip(BLANK))
    if len(pair) == 2:
        old, new = map(_git_name, pair)
        if _paired_prefixes(old, new):
            return old[2:], old, new
        if old == new and old:
            return old, old, new
    raise PatchError("Conflicting Git paths or unsupported file rename")


def _unified_name(match, git=None):
    return _git_name(match[1] if git or match[2] else match[1].rstrip(BLANK))


def _unified_target(src, dest, git, anchored=False, files=None):
    old, new = _unified_name(src, git), _unified_name(dest, git)
    if old == new == "/dev/null":
        raise PatchError("Expected a file path in unified diff headers")
    names = [name for name in (old, new) if name != "/dev/null"]
    if git is not None:
        target, before, after = git
        for name, expected in ((old, before), (new, after)):
            if name not in (expected, target, "/dev/null", "a/" + target, "b/" + target):
                raise PatchError("Conflicting Git and unified diff paths")
        return target
    if old != new and _paired_prefixes(old, new):
        return old[2:]
    if (old.startswith(("a/", "b/")) and new.startswith(("a/", "b/"))
            and old[2:] != new[2:]):
        raise PatchError("Conflicting unified diff paths")
    target = re.sub("^[ab]/", "", names[-1])
    if anchored and any(re.sub("^[ab]/", "", name) != target for name in names):
        raise PatchError("Conflicting unified diff paths")
    if not target:
        raise PatchError("Missing unified diff path")
    # The same prefix on both sides can also be a directory named a or b.
    if old == new != target and files is not None and files.get(old) is not None and files.get(target) is None:
        return old
    return target


def check_header_target(path, sections, files):
    """Refuse identical `a/x` headers if both a/x and x exist."""
    for patch in sections:
        lines = _split_lines(patch)
        pair = header_pair(lines, 0)
        names = {_unified_name(side) for side in pair} if pair else {path}
        if path not in names and len(names) == 1 and files.get(path) is not None and files.get(*names) is not None:
            raise PatchError(f"Headers can name either {names.pop()} or {path}", "ambiguous", path)


def _names_one_file(lines, i):
    """Tell a strict file header from changed rows such as '--- a comment'."""
    if not lines[i].startswith("--- ") or i + 1 == len(lines) or not lines[i + 1].startswith("+++ "):
        return False
    old, new = (line[4:].partition("\t")[0].rstrip(BLANK) for line in lines[i:i + 2])
    if old.startswith('"') and new.startswith('"'):
        old, new = old[1:], new[1:]
    return (old == "/dev/null") != (new == "/dev/null") or (
        old.startswith("a/") and new.startswith("b/") and old[2:] == new[2:] != "")


def _is_file_header(lines, i):
    """A hunk has to follow a file header, except that a deletion can end the patch."""
    if not _names_one_file(lines, i):
        return False
    following = next((line for line in lines[i + 2:] if line), None)
    if following is None:
        return lines[i + 1][4:].partition("\t")[0].rstrip(BLANK) == "/dev/null"
    return following.startswith("@@")


def _before_hunk(lines, i):
    return next((line.startswith("@@") for line in lines[i:] if line), False)


def _is_epoch(line):
    match = _TIMESTAMP.search(line)
    try:
        return bool(match) and datetime.strptime(match[1] + match[2], "%Y-%m-%d %H:%M:%S%z").timestamp() == 0
    except (ValueError, OverflowError):
        return False


def _absent_side(old, new, lines, i):
    """`diff -N` marks an absent file with the Unix epoch and an empty range."""
    while i < len(lines) and not lines[i]:
        i += 1
    header = _HUNK_HEADER_RE.match(lines[i]) if i < len(lines) else None
    if header and header.group(3, 4) == ("0", "0") and _is_epoch(new) and not _CREATE_HEADER.fullmatch(old):
        return old, "+++ /dev/null"
    if header and header.group(1, 2) == ("0", "0") and _is_epoch(old) and not _DELETE_HEADER.fullmatch(new):
        return "--- /dev/null", new
    return old, new


def _trailing_text(lines, i):
    """Find text after a complete counted hunk. Return where the hunk and that text end.

    A mail signature or a separator such as 'diff -ru' or 'Index:' belongs to
    no file. Keep everything if it includes changes: the counts can be low.
    """
    if i < len(lines) and lines[i].startswith("\\"):
        i += 1
    end = i
    signature = _is_signature(lines, i)
    # Text below a hunk that declares no rows can be the lost rows themselves.
    if not signature and lines[i - 1].startswith("@@"):
        return i, i
    if not signature and i < len(lines) and lines[i].startswith((" ", "+", "-", "\\")):
        return i, i
    while end < len(lines) and not (lines[end] == SEARCH or lines[end].startswith("@@") or starts_file(lines, end)):
        if not signature:
            if lines[end].startswith("*** "):
                break
            if lines[end].startswith(("+", "-", "\\", "GIT binary patch", "Binary files ")):
                return i, i
        end += 1
    return i, end


def _envelope_body(body, verbatim=False):
    """Drop separators around counted hunks and add an omitted first @@, unless `verbatim`."""
    first = next(i for i, row in enumerate(body) if row)
    if body[first].startswith("@@"):
        body = body[first:]
    rows = []
    i = 0
    while i < len(body):
        counted = _counted_hunk_end(body, i) if body[i].startswith("@@") else None
        if counted:
            end, resume = _trailing_text(body, counted[0])
            rows.extend(body[i:end])
            i = resume
        else:
            rows.append(body[i])
            i += 1
    return rows if verbatim or rows[0].startswith("@@") else ["@@", *rows]


def _envelope_sections(lines, anchored, salvage=None):
    """Translate directives to per-file sections before any apply can start."""
    diffs = []
    inside = False
    operation = path = broken = None
    body = []
    outside = []
    above = 0

    def leave():
        nonlocal outside
        if salvage is not None:
            salvage.outside.append([above, outside])
        outside = []

    def drop_blank_tail():
        while body and not body[-1]:
            body.pop()

    def refuse(message):
        nonlocal broken
        if salvage is None:
            raise PatchError(message)
        broken = broken or PatchError(message)

    def finish():
        nonlocal broken, above
        drop_blank_tail()
        above += _count_edits(body) if operation else 0
        if operation == "Add" and any(not line.startswith("+") for line in body):
            refuse("Expected + lines in Add File")
        if operation == "Delete" and body:
            refuse("Unexpected Delete File contents")
        if operation == "Update" and not any(line.startswith(("-", "+")) for line in body):
            refuse("Empty Update File")
        if broken:
            diffs.append(Part(path, "\n".join([f"*** {operation} File: {path}", *body]), broken))
            broken = None
            return
        if operation == "Add":
            section = ["--- /dev/null", f"+++ b/{path}"]
            if body:
                # Add File requires a leading + even for literal + lines.
                # Carry this distinction when exposing the unified patch.
                label = " *** Add File" if any(re.match(r"^\+\+(?!\+)", line) for line in body) else ""
                section.extend([f"@@ -0,0 +1,{len(body)} @@{label}", *body])
        elif operation == "Delete":
            section = [f"--- a/{path}", "+++ /dev/null"]
        elif operation == "Update":
            section = _envelope_body(body, verbatim=salvage is not None)
        else:
            return
        # Without its line feed, the CRLF of a last row would look like a lone carriage return.
        lost = operation == "Update" and section[-1].endswith("\r")
        diffs.append(Part(path, "\n".join(section) + "\n" * lost, None, operation == "Update"))

    for i, line in enumerate(lines):
        marker = line.rstrip(BLANK)
        if line == SEARCH or not inside and (starts_file(lines, i) or line.startswith("@@")):
            raise PatchError("Mixed envelope and other edits")
        if marker == "*** Begin Patch":
            if inside:
                raise PatchError("Nested Begin Patch")
            inside = True
            leave()
        elif not inside:
            outside.append(line)
        else:
            directive = re.fullmatch(r"\*\*\* (Add|Delete|Update) File:(.*)", marker)
            if marker == "*** End Patch" or directive:
                finish()
                body = []
                if directive:
                    operation, path = directive[1], directive[2].strip(BLANK)
                    if not path or "\t" in path or "\0" in path:
                        raise PatchError("Invalid file path in patch envelope")
                else:
                    inside, operation, path = False, None, None
            elif marker == _END_OF_FILE and operation == "Update":
                if anchored:
                    drop_blank_tail()
                body.append(_END_OF_FILE)
            elif not operation and not marker:
                continue
            elif not operation:
                raise PatchError("Unexpected patch directive")
            elif marker.startswith("***"):
                refuse("Unexpected patch directive")
                body.append(line)
            elif line.startswith("@@") and salvage is not None:
                body.append(line.removesuffix("\r"))
            elif line.startswith("@@"):
                if anchored:
                    drop_blank_tail()
                # Spell a named hunk label as the heading of a hunk without
                # line numbers. It can only choose between equal matches.
                label = marker[2:].strip(BLANK)
                body.append(marker if _HUNK_HEADER_RE.match(marker) else f"@@ @@ {label}" if label else "@@")
            else:
                body.append(line)
    if inside and salvage is None:
        raise PatchError("Missing End Patch")
    if inside:
        salvage.cut_off = True
        finish()
    leave()
    return diffs


def _patch_groups(diff_text, *, anchored=False, files=None, complete=False):
    groups = _parse_groups(diff_text, anchored, files, complete, strict=True)
    if anchored:
        from ._hunks import check_groups
        check_groups(groups, files or {})
    return groups


def _parse_groups(diff_text, anchored=False, files=None, complete=False, strict=False):
    """Split a proposal by file. `files.get` settles headers that text alone cannot.

    `complete` tells that the text cannot be cut off. A `strict` caller refuses a sample.
    """
    if anchored and "\0" in diff_text:
        raise PatchError("Invalid patch")
    diff_text = diff_text.removeprefix("\ufeff")
    patches: list[FencedPatch] | None = [] if anchored else None
    fences: dict[int, str | None] = {}
    edits = read_edit_blocks(diff_text, patches=patches, complete=complete, fences=fences)
    if anchored and edits == []:
        raise PatchError("Incomplete, unlabelled or mixed edit formats")
    if edits is not None:
        if files is not None:
            if any(writes_diff(files.get(edit.path), edit) for edit in edits):
                raise PatchError("A whole-file block holds a diff")
            _check_outside(_salvage_reply(diff_text, files))
        groups = _group_sections(Part(e.path, e.patch) for e in edits)
        return [(path, ["\n".join(blocks)]) for path, blocks in groups]

    loose = []
    options = anchored, files, strict
    if files is None:
        sections = _read_sections(diff_text, patches, fences, complete, options)
        # Without the files nothing tells whether they have the path.
        return _group_sections(_attempt(_name_hunks, diff_text, patches, sections, (anchored, _NoFiles(), strict), True)
                               or sections)
    sections, refusal = None, None
    try:
        sections = _read_sections(diff_text, patches, fences, complete, options, lambda: loose.append(True))
    except PatchError as exc:
        refusal = exc
    if loose or fences or "```" in diff_text or "~~~" in diff_text:
        named = _name_hunks(diff_text, patches, sections, options)
        sections = sections if named is None else named
    if sections is None:
        raise refusal
    return _group_sections(sections)


class _NoFiles:
    def get(self, _path):
        return None


def _read_sections(diff_text, patches, fences, complete, options, on_loose=None):
    """The sections that the file headers alone tell."""
    if not patches:
        raw = diff_text if patches is not None else _prefer_fenced_diff_blocks(diff_text, complete, labelled=fences)
        patches = [FencedPatch(raw, _framing(diff_text) or _framing(raw), raw == diff_text)]
    sections = [section for patch in patches
                for section in _parse_sections(patch.text, patch.framing, *options, on_loose=on_loose)]
    # Only the end of an unfenced reply can be missing. An envelope has its own end.
    if sections and patches[-1].open and not complete and not _holds_envelope(_split_lines(patches[-1].text)):
        path, last = sections[-1][:2]
        try:
            _refuse_cut_off(last)
        except PatchError as exc:
            raise PatchError(str(exc), exc.code, path, exc.reason) from exc
    return sections


def _salvage_reply(diff_text, files):
    return _attempt(read_reply, diff_text, files, None)


def _check_outside(reply):
    """Refuse a reply with an edit that no section holds. It would be lost without a word."""
    if reply and reply[3]:
        raise PatchError("Edits outside the patch")


class _LabelConflict(PatchError):
    def __init__(self):
        super().__init__("The line above a fence and the file header name different files")


def _name_hunks(diff_text, patches, sections, options, any_name=False):
    """Give each hunk without a complete header to the file that a line above it names, as apply_partial() does.

    `sections` is what the headers alone tell, or None. `any_name` accepts a path that
    `files` does not have. Return None if no other line names a file. Raise PatchError if
    the file of an edit is unclear.
    """
    files = options[1]
    # A mail or a commit above a Git diff may quote a change.
    if re.match("(?:From|commit) [0-9a-f]{7,}", diff_text) and not re.search("^(?:```|~~~)", diff_text, re.M):
        diff_text = re.sub(r"\A.*?^(?=diff --git )", "", diff_text, count=1, flags=re.M | re.S)
    reply = _salvage_reply(diff_text, files)

    def count(parts):
        return sum(_count_edits(_split_lines(part.patch)) for part in parts)

    def changes(parts):
        return sum(sum(map(_is_changed, _split_lines(part.patch))) for part in parts)

    if not reply:
        if sections is not None and len(loose_edits(diff_text, files)) > count(sections):
            raise PatchError("An edit has no usable form")
        if _conflicting_labels(diff_text, files):
            raise _LabelConflict()
        return None
    _check_outside(reply)
    found, _, cut_off, _ = reply
    errors = [part.error for part in found if part.error]
    if any(isinstance(error, _LabelConflict) for error in errors):
        raise _LabelConflict()

    def is_bare(patch):
        rows = _split_lines(patch.text)
        at = next((i for i, row in enumerate(rows) if row.startswith("@@")), None)
        return at is not None and not any(starts_file(rows, i) for i in range(at))

    # A later fence can name the file of an earlier one again, which has headers.
    if all(part.path is not None for part in found) and (sections is not None or not any(map(is_bare, patches or ()))):
        short = sections is not None and (count(sections) < count(found) or changes(sections) < changes(found))
        # A fence in another language can hold a second patch.
        if patches and short:
            raise PatchError("Edits outside the patch")
        if patches is not None or not short or "```" not in diff_text and "~~~" not in diff_text:
            return None
    if errors:
        raise errors[0]
    if cut_off:
        raise PatchError("The reply is cut off")
    lines = _split_lines(diff_text)
    end = 0
    for patch in patches or ():
        # Anchored callers never guess that a later fence continues the file of an earlier one.
        if patch.path is None and re.match(r"\s*@@", patch.text) and not _last_label(lines[end:patch.row], files):
            raise PatchError("Hunk without a file header")
        end = patch.end
    named = []
    for part in found:
        text, label = part.patch, part.label
        if part.path is None:
            if not label or label.name == "/dev/null" or not any_name and files.get(label.name) is None:
                raise PatchError("Hunk without a file header")
            # The label line becomes two header lines.
            old, new = header_name("a/" + label.name), header_name("b/" + label.name)
            text = re.sub(r"\A(\r\n|\r|\n)", lambda eol: f"--- {old}{eol[1]}+++ {new}{eol[1]}", text[len(label.line):])
        named += _parse_sections(text, _framing(text), *options)
    return named


def header_name(path):
    """Git quotes a path that a header line could not hold as it is."""
    if not re.search(r'["\\\x00-\x1f\x7f]|^ | $', path):
        return path
    names = {"\t": "t", "\n": "n", "\r": "r", '"': '"', "\\": "\\"}
    return '"' + re.sub(r'["\\\x00-\x1f\x7f]', lambda c: "\\" + (names.get(c[0]) or f"{ord(c[0]):03o}"), path) + '"'


def _conflicting_labels(diff_text, files):
    """The files whose header stands below a line that names another file, each with that name."""
    lines, found = _split_lines(diff_text), {}
    above = ""

    def compare(inner, info):
        # One word without backticks is often no name, as in "Patch".
        labels = [name for line in (_info_target(info), above) if (name := label_name(line, files))
                  and (names_path(name) or line.startswith("`")) and not is_patch_file(name)]
        at = next((j for j, line in enumerate(inner) if line.startswith("@@") or header_pair(inner, j)), len(inner))
        pair = header_pair(inner, at)
        path = pair and labels and _attempt(_unified_target, *pair, None, False, files)
        if not path:
            return

        def agrees(name):
            return name == path or path.endswith("/" + name) or name.endswith("/" + path)

        other = next((name for name in labels if not agrees(name) and not agrees(re.sub("^[ab]/", "", name))), None)
        if other:
            found[path] = other

    i = 0
    while i < len(lines):
        fence = _FENCE.fullmatch(lines[i])
        if fence:
            start = i
            i += 1
            while i < len(lines) and lines[i].rstrip(BLANK) != fence[1]:
                i += 1
            compare(lines[start + 1:i], fence[2].strip(BLANK))
            above = ""
        elif starts_patch(lines, i):
            compare(lines[i:i + 16], "")
            above = ""
        elif lines[i].strip(BLANK):
            above = lines[i]
        i += 1
    return found


def _holds_envelope(lines):
    return any(line.rstrip(BLANK) == "*** Begin Patch" for line in lines)


_MISSING_ENDS = ("```", REPLACE, f"{REPLACE}\n```", f"{DIVIDER}\n{REPLACE}", f"{DIVIDER}\n{REPLACE}\n```")


def read_reply(diff_text, files, only):
    """Read a reply for a caller that reports on each hunk.

    Return the sections in order, one for each edit block, the format (unified,
    envelope or blocks), whether the reply is cut off, and each LooseEdit beside the
    sections, with the number of edits above it and the file of the last one. A section that cannot be used does
    not stop the others. `only` is the file of hunks and SEARCH blocks that name none. Raise PatchError
    if the formats are mixed, or an edit is incomplete or has no usable form.
    """
    diff_text = diff_text.removeprefix("\ufeff")
    salvage, unnamed = Salvage(files, only), only is not None
    fences: dict[int, str | None] = {}
    edits = read_edit_blocks(diff_text, complete=True, fences=fences)
    if edits == [] and unnamed:
        edits = read_edit_blocks(diff_text, single_file=True, complete=True)
    if edits == []:
        # If the last block only lacks its end, the blocks above it are complete.
        for end in _MISSING_ENDS:
            closed = read_edit_blocks(f"{diff_text}\n{end}\n", single_file=unnamed, complete=True)
            if closed:
                added = (end.removesuffix("\n```") if REPLACE in end else end) + "\n"
                closed[-1].patch = closed[-1].patch.removesuffix(added)
                edits, salvage.cut_off = closed, True
                break
    if edits == []:
        raise PatchError("Incomplete, unlabelled or mixed edit blocks")
    if edits:
        sections, form = _block_sections(edits, _split_lines(diff_text), salvage), "blocks"
    else:
        raw = _prefer_fenced_diff_blocks(diff_text, salvage=salvage, labelled=fences)
        framing = _framing(diff_text) or _framing(raw)
        sections = _parse_sections(raw, framing, False, files, False, salvage)
        conflicts = _conflicting_labels(diff_text, files)
        for at, part in enumerate(sections):
            other = conflicts.get(part.label.name if part.path is None and part.label else part.path)
            if other is not None and not part.error:
                # Keep the other name, so that the patch does not look clear on its own.
                eol = _LINE_BREAK.search(part.patch)
                patch = part.patch if part.path is None else f"`{other}`{eol[0] if eol else chr(10)}{part.patch}"
                sections[at] = part._replace(patch=patch, error=_LabelConflict())
        envelope = _holds_envelope(_content_lines(raw, framing is None and "\r" in raw))
        form = "envelope" if envelope else "unified"
        if raw == diff_text and sections and not sections[-1].error and not envelope:
            try:
                _refuse_cut_off(sections[-1].patch)
            except PatchError:
                salvage.cut_off = True
        if not sections and loose_edits(diff_text, files):
            raise PatchError("No edit has a usable form")
    # An edit without a name of its own follows the file above it.
    names = [part.label.name if part.path is None and part.label else part.path
             for part in sections for _ in range(_count_edits(_split_lines(part.patch)))]
    beside = [(above, edit, names[min(above, len(names)) - 1] if above and names else None)
              for above, lines in salvage.outside for edit in loose_edits("\n".join(lines), files)]
    return sections, form, salvage.cut_off, sorted(beside, key=lambda item: item[0])


def _block_sections(edits, lines, salvage):
    sections = []
    end, label = 0, None
    for edit in edits:
        around = lines[end:edit.row]
        salvage.outside.append([len(sections), around])
        end = edit.row + len(_split_lines(edit.patch)) - (edit.path is not None)
        if end < len(lines) and re.fullmatch("`{3,}|~{3,}", lines[end].rstrip(BLANK)):
            end += 1  # The end of the fence around it
        # A block without a path belongs to the last file that was named.
        if edit.path is not None:
            label = Label(edit.path, f"`{edit.path}`")
        else:
            label = _last_label(around, salvage.files) or label
        sections.append(Part(edit.path, edit.patch, None, False, label))
    salvage.outside.append([len(sections), lines[end:]])
    return sections


def _example_rows(lines):
    """The rows inside code fences that hold no edit."""
    found = set()
    i = 0
    while i < len(lines):
        fence = _FENCE.fullmatch(lines[i].rstrip(BLANK))
        if fence:
            start = i + 1
            i = next((j for j in range(start, len(lines)) if lines[j].rstrip(BLANK) == fence[1]), len(lines))
            inner = lines[start:i]
            if i < len(lines) and not any(_is_changed(row) or row.startswith("@@") or starts_patch(inner, j)
                                          for j, row in enumerate(inner)):
                found.update(range(start, i))
        i += 1
    return found


def _parse_sections(diff_text, framing, anchored, files, strict, salvage=None, on_loose=None):
    """Split a unified diff by file. `on_loose` is called for text that is no part of a diff."""
    lines = _content_lines(diff_text, framing is None and "\r" in diff_text)
    diffs = []
    path = None
    section = []
    broken = None  # The first error of this section, if the caller wants the others.
    broken_git = False

    if _holds_envelope(lines):
        return _envelope_sections(lines, anchored, salvage)

    # The closing fence of a sample in another language is not mere trailing
    # text. Keep it in the section, so that a strict caller refuses the sample.
    opening = next((line for line in lines if line.startswith(("```", "diff --git ", "--- "))), "")
    sample = strict and not anchored and opening[:3] == "```" and opening[3:].strip(BLANK) not in ("", "diff", "patch")

    @cache
    def source_rows(name):
        text = files.get(name) if files is not None and name else None
        return frozenset(_split_lines(text if isinstance(text, str) else ""))

    def boundary(i):
        """End an overcounted hunk at a file header, unless this file has that text.

        The header needs a hunk below it, except for a caller that reports on each hunk.
        """
        starts_file = _is_file_header if salvage is None else _names_one_file
        return (not indexed and starts_file(lines, i)
                and lines[i].removesuffix("\r")[1:] not in source_rows(path))

    def drop_blank_tail():
        """Blank lines often separate hunks and files. They are no evidence of a blank row."""
        while anchored and not section[-1]:
            section.pop()

    def check_operation_name():
        """`new file mode` may repeat the path on both sides. Other operations must agree."""
        kind = _file_operation("\n".join(row for row in section if not _GIT_METADATA.fullmatch(row)))
        named = {"new": "create", "deleted": "delete"}.get(operation)
        if anchored and named not in (None, kind) and (named, kind) != ("create", None):
            raise PatchError("Git metadata disagrees with the file headers", path=path)

    def join(rows, eol):
        """Without its line feed, the CRLF of a last row would look like a lone carriage return."""
        lost = eol == "\n" and rows[-1].endswith("\r") and not diff_text.endswith("\r")
        return eol.join(rows) + "\n" * lost

    def finish():
        nonlocal path, section, broken, broken_git, git_preamble, operation, label, stray, hunks, above
        nonlocal implicit_deletion, unplaced_rows, indexed, in_hunk, in_rows
        # Indexed rows are literal unless their framing shows a conversion.
        eol = framing if framing and indexed else "\n"
        below = []
        if stray:
            section, below = section[:stray_at], section[stray_at:]
        if path is not None or broken:
            if implicit_deletion and section[1:2] != ["+++ /dev/null"]:
                section.insert(1, "+++ /dev/null")
            drop_blank_tail()
            if salvage is not None and not section[-1]:
                section.append("")  # Joining would turn a last blank row into a mere line break. Its hunk may count it.
            diffs.append(Part(path, join(section, eol), broken))
            above += not hunks
        elif salvage is not None:
            finish_bare(eol)
        if salvage is not None:
            salvage.outside.append([above, below])
        path, section, git_preamble, operation = None, [], None, None
        broken = label = stray = None
        broken_git = implicit_deletion = unplaced_rows = indexed = in_hunk = in_rows = False
        hunks = 0

    def finish_bare(eol):
        nonlocal above
        certain = salvage.fenced or label is not None and _is_header_line(label.line)
        first = next((k for k, row in enumerate(section) if row.startswith("@@") or (
            _starts_rows(section, k, certain) and not (_is_header_line(row) and _loose_name(row, files)))), None)
        if first is None:
            salvage.outside.append([above - hunks, section])
            return
        while _is_changed(section[first]) and first and section[first - 1].startswith(" "):
            first -= 1
        end = len(section) if hunks else _loose_end(section, first)
        salvage.outside.append([above - hunks, section[:first]])
        above += not hunks
        salvage.outside.append([above, section[end:]])
        patch = join([*([label.line] if label else []), *section[first:end]], eol)
        if label and label.line.startswith(_DELETES):
            diffs.append(Part(label.name, patch, PatchError("Unexpected Delete File contents")))
        else:
            diffs.append(Part(None, patch, None, True, label))

    def track(line, i):
        """Follow the lines that name a file. Where the hunk of another file begins, a new section does too.

        Tell whether the line only names the same file again.
        """
        nonlocal stray, stray_at, sure, doubted
        if i in examples:
            return False
        name = _loose_name(line, files) or _fence_name(line, files)
        if name and not ((in_hunk or in_rows) and re.sub("^[-+]", "", line) in source_rows(path)):
            same = (name == (label and label.name if path is None else path)
                    and not re.match(r"\*\*\* (?:Add|Delete)", line))
            stray, stray_at, sure = None if same else Label(name, line), len(section), None
            return same
        unclear = stray is not None and sure is not None
        named = doubted if unclear else stray
        here = named.name if named else path if path is not None else label.name if label else salvage.only
        # A list can name the next file.
        is_row = line.startswith(("-", "+", " ", "\\")) and not (
            line[0] == "-" and _is_item(line) and line[1:] not in source_rows(path))
        same = None
        if here is not None and not is_row and not ((in_hunk or in_rows) and line in source_rows(path)):
            same = _speaks_of(line, here, files)
        if same is False and not unclear:
            stray, stray_at, doubted = Label("/dev/null", _UNCLEAR), stray_at if named else len(section), named
            # Directly below the rows of a hunk, it can be one that lost its marker.
            sure = not (in_hunk or in_rows) or not i or not lines[i - 1].strip(BLANK)
        elif unclear and same:
            stray, sure = named, None
        elif unclear and ((in_hunk or in_rows) and is_row and not _is_item(line)
                          or not sure and line.strip(BLANK) and not _FENCE.fullmatch(line)):
            stray = None
        if not stray or sure is not None or stray.line.startswith(_DELETES):
            return False
        if line.startswith(("-", "+", " ")) if _is_header_line(stray.line) else _starts_rows(lines, i, salvage.fenced):
            start_stray()
        elif (in_hunk or in_rows) and is_row and not _is_item(line):
            stray = None  # The rows of the same hunk show that the label is a row that lost its marker.
        return False

    def start_stray():
        """The rows below belong to the file that `stray` names."""
        nonlocal section, label
        name, rest = stray, section[stray_at + 1:]
        del section[stray_at:]
        first = len(rest)
        while first and rest[first - 1].startswith(" "):
            first -= 1
        finish()
        # Rows above its first @@ line belong to it too.
        salvage.outside.append([above, [f"`{name.name}`", *rest[:first]]])
        label, section = name, rest[first:]

    def salvaged(check, *args):
        """The result of a check. Its error ends only this section if the caller reports on each hunk."""
        nonlocal broken
        try:
            return check(*args)
        except PatchError as exc:
            if salvage is None:
                raise
            broken = broken or exc
            return None

    def check_supported(line):
        if _SPECIAL_MODE.fullmatch(line):
            raise PatchError("Symbolic link and submodule patches are unsupported", path=path)
        if line.startswith(_UNSUPPORTED):
            raise PatchError("File rename, copy and binary patches are unsupported", path=path)

    implicit_deletion = unplaced_rows = False
    git_preamble = operation = None
    indexed = in_hunk = False
    in_rows = False  # Changed rows follow a complete header without a hunk line.
    hunks = 0
    # Without a complete header, another line can still name the file. Only a caller that reports
    # on each hunk gets it. `stray` is such a line below the last hunk, at `stray_at` in the section.
    label = stray = None
    # A sentence about another file makes it unclear, and `sure` is no longer None. Then `doubted` is the line that it was before.
    stray_at, sure, doubted = 0, None, None
    examples = set() if salvage is None else _example_rows(lines)  # They name no file.
    above = 0  # All edits up to here
    i = 0
    while i < len(lines):
        # In a patch with mixed framing, only hunk rows can carry a literal CR.
        line = lines[i].removesuffix("\r")
        pair = header_pair(lines, i)
        if salvage is not None and pair is None and _is_git_header(line):
            finish()
        git = salvaged(_git_target, line) if pair is None else None
        if git is None and broken and not section:
            git_preamble, broken_git = None, True
        elif git is not None:
            finish()
            path, git_preamble = git[0], git
        elif line.startswith("@@"):
            if path is None and anchored:
                raise PatchError("Hunk without a file header")
            if path is None and on_loose:
                on_loose()
            if unplaced_rows:
                raise PatchError("Expected @@ before the changed lines", path=path)
            if stray:
                start_stray()
            drop_blank_tail()
            git_preamble, in_hunk = None, True
            hunks += 1
            above += 1
            # In a counted hunk even paired ---/+++ lines can be payload.
            counted = _counted_hunk_end(lines, i, boundary)
            if counted and not counted[1] and salvage is not None and not lines[counted[0]]:
                counted = None  # A blank row ends it above the header. Then it can hold a label.
            if counted is not None:
                end, complete = counted
                quoted = sample and end < len(lines) and lines[end].rstrip(BLANK) == "```"
                end, resume = _trailing_text(lines, end) if complete and not quoted else (end, end)
                if on_loose and not _is_signature(lines, end) and any(row.strip(BLANK) for row in lines[end:resume]):
                    on_loose()
                section.extend([line, *lines[i + 1:end]])
                in_hunk = False
                if salvage is not None:
                    salvage.outside.append([above, lines[end:resume]])
                    for j in range(end, resume):
                        track(lines[j], j)
                i = resume
                continue
        else:
            if line == SEARCH:
                raise PatchError("Mixed edit formats", path=path)
            if on_loose and not pair and line.strip(BLANK) and (
                    path is None or hunks or not (_GIT_METADATA.fullmatch(line) or _is_signature(lines, i))):
                on_loose()
            if salvage is not None and not pair and (hunks or in_rows or path is None and not broken) and track(line, i):
                i += 1
                continue
            if path is not None and not hunks:
                if _is_signature(lines, i):
                    i, git_preamble = _trailing_text(lines, i)[1], None
                    continue
                if anchored and re.match(r"[ \t]+@@", line):
                    raise PatchError("Indented hunk header", path=path)
                salvaged(check_supported, line)
                indexed = indexed or _GIT_INDEX.fullmatch(line.removesuffix("\r")) is not None
                named = _MODE_OPERATION.match(line)
                if anchored and named and operation and named[1] != operation:
                    raise PatchError("Conflicting Git modes", path=path)
                operation = named[1] if named else operation
                if named and git_preamble:
                    implicit_deletion = implicit_deletion or named[1] == "deleted"
                elif named:
                    check_operation_name()
            # A following hunk also identifies file boundaries in LLM diffs
            # with a bare @@ or an inaccurate line count.
            if pair and (not in_hunk or _before_hunk(lines, i + 2) or boundary(i)
                         or anchored and not section[-1]):
                if not git_preamble and not broken_git:
                    finish()
                path = None if broken_git else salvaged(_unified_target, *pair, git_preamble, anchored, files)
                implicit_deletion = False
                section.extend(_absent_side(*(side.string for side in pair), lines, i + 2))
                check_operation_name()
                git_preamble, in_hunk, broken_git = None, False, False
                i += 2
                continue
            if anchored and path is not None and not hunks and line.startswith(("+", "-", "\\")):
                # A deletion without a hunk has to account for its rows itself.
                if git_preamble or _file_operation("\n".join(section)) != "delete":
                    raise PatchError("Expected @@ before the changed lines", path=path)
                unplaced_rows = True
            in_rows = in_rows or path is not None and not hunks and _is_changed(line)
        literal_row = hunks or salvage is not None and line.startswith(("-", "+"))
        section.append(lines[i] if literal_row and not line.startswith("@@") else line)
        i += 1
    finish()
    return diffs


# ---------------------------------------------------------------------------
# In-memory appliers used by smartapply before (and as a check on) the LLM.
# ---------------------------------------------------------------------------

_HUNK_HEADER_RE = re.compile(
    r"^@@(?: -([0-9]+)(?:,([0-9]+))?)?(?: \+([0-9]+)(?:,([0-9]+))?)? @@"
)
_AMBIGUOUS = object()


def _hunk_offset(header):
    # With zero old lines, the coordinate names the line before the insertion.
    return max(0, int(header[1] or 1) - (0 if header[2] == "0" else 1))


def _counted_hunk_end(lines, start, boundary=None):
    """Find the end of a counted hunk and whether its counts were met.

    Return None to use the lenient parser for inaccurate ranges. `boundary`
    recognizes a file header that ends a hunk whose counts are too high.
    """
    header = _HUNK_HEADER_RE.match(lines[start])
    if not header or header[1] is None or header[3] is None:
        return None
    if any(len(n or "") > 32 for n in header.groups()):
        return None
    old, new = int(header[2] or 1), int(header[4] or 1)
    i = filled = start + 1
    while old or new:
        if i >= len(lines):
            return None
        if boundary and boundary(i):
            return i, False
        prefix = lines[i][:1]
        if not prefix:
            # Editors strip the space from a blank context row.
            filled = max(filled, i)
            while filled < len(lines) and not lines[filled]:
                filled += 1
            if filled == len(lines) or lines[filled][0] not in " +-":
                return None
            if header_pair(lines, filled):
                return (i, False) if boundary and boundary(filled) else None
            prefix = " "
        if prefix not in " +-\\":
            return None
        if prefix in " -":
            old -= 1
        if prefix in " +":
            new -= 1
        if old < 0 or new < 0:
            return None
        i += 1
    return i, True


def _is_ellipsis(text):
    """True for unified-diff 'skip some lines' markers, not literal file text."""
    return text.strip() in {"...", "…", "....", ".."}


# Whole-line similarity at or above this counts as the same context line.
# 0.91 accepts the Express path/await drift in hard_drifted_js (~0.91–0.93)
# and rejects case-only drift such as `False` vs `false` (~0.909) and
# signature rewrites such as `def total(items)` vs `def total(self, items)`.
_CONTEXT_ANCHOR_MIN = 0.91
_IDENT_PAIR_MIN = 0.55
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# Scoring two long lines takes seconds. They have to be trivially equal.
_MAX_SCORED_LENGTH = 1024


def _trivial_key(line):
    """Identity ignoring whitespace and trailing semicolons.

    `TIMEOUT = 30` and `TIMEOUT=30` are the same line, as are `res.json(user)`
    and `res.json(user);`. The comparison is case-sensitive, so `False` and
    `false` stay different.
    """
    collapsed = _JS_SPACE.sub("", line or "")
    while collapsed.endswith(";"):
        collapsed = collapsed[:-1]
    return collapsed


def _same_trivial(a, b):
    return a == b or _trivial_key(a) == _trivial_key(b)


def _context_anchor_score(diff_line, file_line):
    """How confidently `diff_line` is a trivial drift of `file_line`.

    1.0 means whitespace/semicolons only. Otherwise a sequence ratio, so a
    drifted path or a missing `await` can still count as that context line.
    The ratio of a very long line is 0.
    """
    if _same_trivial(diff_line, file_line):
        return 1.0
    left = _trivial_key(diff_line)
    right = _trivial_key(file_line)
    if min(len(left), len(right)) < 4 or max(len(left), len(right)) > _MAX_SCORED_LENGTH:
        return 0.0
    return difflib.SequenceMatcher(None, left, right).ratio()


def _lines_match(diff_line, file_line):
    """True when a model line is the file line or a trivial drift of it."""
    return (
        _same_trivial(diff_line, file_line)
        or _context_anchor_score(diff_line, file_line) >= _CONTEXT_ANCHOR_MIN
    )


# ECMAScript whitespace. The rename threshold in the JS runtime is measured
# over UTF-16 code units, including both units of each astral character.
_JS_BLANK = "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
_JS_SPACE = re.compile(f"[{_JS_BLANK}]+")
_ASTRAL = re.compile("[\U00010000-\U0010ffff]")


def _surrogates(match):
    code = ord(match[0]) - 0x10000
    return chr(0xD800 + (code >> 10)) + chr(0xDC00 + (code & 0x3FF))


def _rename_key(line):
    """Like _trivial_key, with one character per UTF-16 unit."""
    key = _JS_SPACE.sub("", line).rstrip(";")
    if key.isascii():
        return key
    units = _ASTRAL.sub(_surrogates, key)
    return units if len(units) >= 4 else key  # A shorter key only ever equals itself.


def rarest_row(positions, block):
    """The offset and positions of the block row with the fewest copies in a file.

    Seeding a search with it keeps repetitive files fast, and shows at once
    that a row is missing.
    """
    hits = [positions.get(row, ()) for row in block]
    offset = min(range(len(hits)), key=lambda i: len(hits[i]))
    return offset, hits[offset]


class _Rows:
    """A file's rows, perhaps normalized, with the ascending positions of each text."""

    def __init__(self, rows):
        self.rows = list(rows)
        self.positions = defaultdict(list)
        for i, row in enumerate(self.rows):
            self.positions[row].append(i)

    def between(self, text, low, high):
        hits = self.positions.get(text, ())
        return hits[bisect_left(hits, low):bisect_left(hits, high)]

    def blocks(self, block, cursor=0, hint=None):
        """Yield each start of a nonempty block after the cursor, the nearest to a hint first."""
        offset, hits = rarest_row(self.positions, block)
        low = bisect_left(hits, cursor + offset)
        if hint is None:
            hits = hits[low:]
        else:
            middle = bisect_left(hits, hint + offset, low)
            hits = merge(reversed(hits[low:middle]), hits[middle:], key=lambda i: abs(i - offset - hint))
        for i in hits:
            if self.rows[i - offset:i - offset + len(block)] == block:
                yield i - offset

    def best_match(self, key, low, high, floor, *, backwards=False, inclusive=False):
        """The first row in scan order whose similarity to a key is the highest and above the floor.

        An equal row scores 1, the maximum. For the others, SequenceMatcher is
        slow. Visit them by an upper bound and stop when none can still win.
        """
        equal = self.between(key, low, high)
        if equal:
            return equal[-1 if backwards else 0]
        if not 4 <= len(key) <= _MAX_SCORED_LENGTH:
            return None
        counts = Counter(key).items()
        seen = set()
        bounds = []
        for i in range(high - 1, low - 1, -1) if backwards else range(low, high):
            row = self.rows[i]
            total = len(key) + len(row)
            if (not 4 <= len(row) <= _MAX_SCORED_LENGTH or 2.0 * min(len(key), len(row)) / total < floor
                    or row in seen):
                continue
            seen.add(row)
            bound = 2.0 * sum([min(n, row.count(char)) for char, n in counts]) / total
            if bound >= floor:
                bounds.append((-bound, -i if backwards else i, row))
        best = (-floor, math.inf if inclusive else -math.inf)
        for bound, order, row in sorted(bounds):
            if (bound, order) >= best:
                break
            score = difflib.SequenceMatcher(None, key, row, autojunk=False).ratio()
            best = min(best, (-score, order))
        return None if math.isinf(best[1]) else abs(best[1])


class _Labels:
    """Find the rows of `lines` that hunk labels name."""

    _scans = 0

    def __init__(self, lines):
        self.lines = lines

    def label_row(self, label):
        """The only row whose stripped text is the label, or None."""
        if self._scans == 4:  # A few scans cost less than building the map.
            return self._stripped.get(label)
        self._scans += 1
        rows = [i for i, line in enumerate(self.lines) if label in line and line.strip(BLANK) == label]
        return rows[0] if len(rows) == 1 else None

    @cached_property
    def _stripped(self):
        rows = {}
        for i, line in enumerate(self.lines):
            text = line.strip(BLANK)
            rows[text] = None if text in rows else i
        return rows


class _Index(_Labels):
    """Views of one file for all of its hunks, each built on first use."""

    @cached_property
    def raw(self):
        return _Rows(self.lines)

    @cached_property
    def bodies(self):
        return _Rows(map(_edit_body, self.lines))

    @cached_property
    def keys(self):
        return _Rows(map(_rename_key, self.lines))


def _body_op(pline):
    """Classify one hunk body line.

    Returns ('skip', None), ('ambiguous', None), or (kind, text) where kind
    is 'add', 'del', or 'context'.
    """
    if pline.startswith("\\"):
        # "\ No newline at end of file" — not a content line.
        return ("skip", None)
    # Fence lines (``` / ```bash) are *content* when they carry a diff
    # prefix: markdown files contain them, and dropping them desyncs the
    # hunk's context block from the file (P1). A stray wrapping fence is
    # removed earlier, by extract_diff_blocks in parse_diff_per_file;
    # a bare fence line here classifies as context, as in the JS sibling.
    # "++foo" is ambiguous: a doubled addition marker, or a real line that
    # starts with '+'. Either reading can corrupt the file, so refuse.
    if pline.startswith("++") and not pline.startswith("+++"):
        return ("ambiguous", None)
    if pline.startswith("+"):
        return ("add", pline[1:])
    if pline.startswith("-"):
        return ("del", pline[1:])
    if pline.startswith(" "):
        return ("context", pline[1:])
    return ("context", pline)


class _Hunk(NamedTuple):
    """Parsed operations, with the evidence that places them.

    `label` is None if the header has a line number. Otherwise it is the
    heading after `@@ @@`, or an empty string.
    """

    hint: int
    ops: list
    new_count: int | None = None
    label: str | None = None
    at_end: bool = False
    truncated: bool = False


def _reads_plus_literally(header, ops, plain):
    """Exact counts and an ordinary '+' row show that '++' rows are not doubled markers."""
    return (plain and header is not None and header[1] is not None and header[3] is not None
            and int(header[2] or 1) == sum(kind != "add" for kind, _, _ in ops)
            and int(header[4] or 1) == sum(kind != "del" for kind, _, _ in ops))


def _parse_hunks_detailed(patch, strict_headers, *, literal_plus=False, original=None):
    """Parse hunks, keeping `\\ No newline` markers and `@@` new-line counts.

    Returns a list of _Hunk where each op is a
    (kind, text, no_newline) triple — no_newline records that a
    `\\ No newline at end of file` marker annotated the op — and new_count
    is the hunk header's declared `+` line count (None when the header
    carries no usable numbers). Returns None when the patch cannot be
    parsed, or `_AMBIGUOUS` for a doubled '+' line. `original` is the file, which tells
    whether the line endings of the rows matter.
    """
    hunks = read_hunks(_content_lines(patch, _reads_cr(patch, original)), strict_headers, literal_plus or _indexed(patch))
    # A parsed file header without text hunks is a clean content no-op in JS.
    if hunks == [] and not (strict_headers and re.match(r"(?:diff --git |a/|---?[ \t\r\n\v\f])", patch)):
        return None
    return hunks


def read_hunks(lines, strict_headers, literal_plus):
    """Like _parse_hunks_detailed, for rows without a file header."""
    hunks = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line.lstrip(BLANK).startswith("@@"):
            i += 1
            continue
        header = line.strip(BLANK)
        match = _HUNK_HEADER_RE.match(header)
        hint, new_count, label, at_end = 0, None, "", False
        if match:
            if any(len(n or "") > 32 for n in match.groups()):
                return None
            hint = _hunk_offset(match)
            if match[3] is not None:
                new_count = int(match[4] or 1)
            if match[1] is not None or match[3] is not None:
                label = None
            else:
                label = header[match.end():].strip(BLANK)
        elif header != "@@" and strict_headers:
            return None
        else:
            # A label can also rule out places behind a sloppy header.
            label = header[2:].strip(BLANK)
        ops = []
        doubled = plain = False
        i += 1
        while i < len(lines) and not lines[i].startswith("@@"):
            if lines[i].rstrip(BLANK) == _END_OF_FILE:
                at_end = True
                i += 1
                continue
            kind, text = _body_op(lines[i])
            if kind == "skip":
                # The only skipped lines are "\ No newline" markers; one
                # annotates the previous body line.
                if ops:
                    ops[-1][2] = True
                i += 1
                continue
            if kind == "ambiguous":
                doubled = True
                kind, text = "add", lines[i][1:]
            elif kind == "add":
                plain = True
            ops.append([kind, text, False])
            i += 1
        if (doubled and not literal_plus and not header.endswith("@@ *** Add File")
                and not _reads_plus_literally(match, ops, plain)):
            return _AMBIGUOUS
        if ops or strict_headers:
            # The rest of a hunk without changes can be lost. With exact counts it is only context.
            truncated = (match is not None and match[1] is not None and match[3] is not None
                         and all(kind == "context" for kind, _, _ in ops)
                         and any(int(match[i] or 1) != len(ops) for i in (2, 4)))
            hunks.append(_Hunk(hint, ops, new_count, label, at_end, truncated))
    return hunks


def _parse_hunks(patch, strict_headers, original=None):
    """Parse hunks from a single-file patch.

    Returns a list of (hint, ops), None when the patch cannot be applied by
    this parser, or `_AMBIGUOUS` for a doubled '+' line. Callers must not
    guess at ambiguous lines.
    """
    detailed = _parse_hunks_detailed(patch, strict_headers, original=original)
    if detailed is None or detailed is _AMBIGUOUS:
        return detailed
    return [
        (hunk.hint, [(kind, text) for kind, text, _no_newline in hunk.ops])
        for hunk in detailed
    ]


def _source_endings(original, lines, literal_cr):
    """The terminator of each row and of one after the last. A missing one repeats the last."""
    endings = _LINE_BREAK.findall(original) if "\r" in original and not literal_cr else []
    return endings + (endings[-1:] or ["\n"]) * (len(lines) + 1 - len(endings))


def _join_output(rows, unterminated, literal_cr):
    if rows and unterminated:
        rows[-1] = rows[-1][:-1] if literal_cr else rows[-1].rstrip("\r\n")
    return "".join(rows)


def changed_rows(ops, start, end, finished=False):
    """The changed part of a span, without the context rows around it.

    In a span of the finished edit, the last added rows count as the point they
    were added at.
    """
    kinds = [op[0] for op in ops]
    first, last = 0, len(kinds)
    while first < last and kinds[first] == "context":
        first += 1
    while last > first and kinds[last - 1] == "context":
        last -= 1
    stop = end - (len(kinds) - last)
    while finished and last > first and kinds[last - 1] != "context":
        last -= 1
        stop -= kinds[last] == "add"
    return start + first, stop


def narrow_sites(index, sites, label, at_end, changed=lambda site: site[:2]):
    """Keep the (start, end) spans which the author's own evidence selects, or all of them.

    A label found on exactly one line of the file rules out every span above it.
    It keeps the spans whose `changed` part is in the more deeply indented block
    below it, or those which hold the label line itself. A lone span below that
    block is refused. Several stay, so that the hunk is ambiguous. Without such a
    block every span below the label remains.
    """
    lines = index.lines
    last = [site for site in sites if at_end and site[1] == len(lines)]
    if last or not label:
        return last or sites
    row = index.label_row(label)
    if row is None:
        return sites
    below = [site for site in sites if site[1] > row]
    if not below:
        return below

    def indent(line):
        return len(line) - len(line.lstrip(BLANK))

    end, block = len(lines), False
    for i in range(row + 1, len(lines)):
        if lines[i].strip(BLANK):
            if indent(lines[i]) <= indent(lines[row]):
                end = i
                break
            block = True
    if not block:
        return below
    inside = [site for site in below
              if site[0] <= row or changed(site)[0] > row and changed(site)[1] <= end]
    return inside or (below if len(below) > 1 else [])


def _marks_old_end(ops):
    """Whether the last old row has an end-of-file marker."""
    return next((bool(no_newline) for kind, _, no_newline in reversed(ops) if kind != "add"), False)


def _drops_newline(ops, unterminated):
    """Whether a marker on the last added row removes the final line break.

    If the last old row is marked in a terminated file, that is a mistake, and so is its copy
    on the new row. But a diff repeats a row only to change the line break.
    """
    if unterminated or not _marks_old_end(ops):
        return True
    old = next(op for op in reversed(ops) if op[0] != "add")
    new = next((op for op in reversed(ops) if op[0] != "del"), old)
    return old[0] == "del" and new[0] == "add" and old[1] == new[1]


def repeated(rows, ops, start):
    """The rows which may already hold the result of a hunk that fits at `start`, or an empty list.

    The whole result can already be there and still hold the old rows. So can
    added rows without context above or below them. Then the match does not
    tell whether the file wants the added rows once more.
    """
    lines = rows.rows
    old = [i for i, op in enumerate(ops) if op[0] != "add"]
    end = start + len(old)
    new = [text for kind, text, _ in ops if kind != "del"]
    if any(kind == "add" and text.strip(BLANK) for kind, text, _ in ops):
        offset, seeds = rarest_row(rows.positions, new)
        for seed in seeds[bisect_left(seeds, max(0, start - len(new) + 1) + offset):]:
            at = seed - offset
            if at >= end:
                break
            # Inside the old rows it says nothing about the file.
            if (at < start or at + len(new) > end) and lines[at:at + len(new)] == new:
                return [[at + 1, len(new)]]
    if any(op[0] == "del" for op in ops):
        return []
    above, below = ([text for _, text, _ in rows] for rows in (ops[:old[0]], ops[old[-1] + 1:]))
    first = start - len(above)
    if first < 0 or lines[first:start] != above:
        first = start
    if lines[end:end + len(below)] == below:
        end += len(below)
    return [[first + 1, end - first]] if end - first > len(old) else []


_ALREADY_THERE = "already_there"


def _refuse_repeated(index, ops, start):
    """A model cannot tell either whether the added rows are wanted once more."""
    if any(kind != "add" for kind, _, _ in ops) and repeated(index.raw, ops, start):
        raise _already_there()


def _already_there():
    return PatchError("The added lines may already be there", "ambiguous", reason=_ALREADY_THERE)


def _already_applied(index, ops):
    """Whether the file holds the whole result of a hunk, but not its old rows.

    A hunk which removes rows needs context above and below its changes. Without it,
    its result says little.
    """
    def found(other):
        block = [_edit_body(text) for kind, text, _ in ops if kind != other]
        return next(index.bodies.blocks(block), None) is not None

    if any(kind == "del" for kind, _, _ in ops):
        held = all(kind == "context" and _has_text(text) for kind, text, _ in (ops[0], ops[-1]))
    else:
        held = any(kind == "context" for kind, _, _ in ops)
    return (held and any(kind == "add" and _has_text(text) for kind, text, _ in ops)
            and found("del") and not found("add"))


def _added_between(index, ops, top, end):
    """Whether an insertion of several rows is between its own context, or beside it."""
    runs = [[text for _, text, _ in run] for kind, run in groupby(ops, lambda op: op[0]) if kind == "add"]

    def there(run):
        first = next(index.bodies.blocks(list(map(_edit_body, run)), max(0, top - len(run))), None)
        return first is not None and first <= end

    return (all(kind != "del" for kind, _, _ in ops)
            and all(len(run) > 1 and any(map(_has_text, run)) and there(run) for run in runs))


def _find_block(index, hunk, cursor, unterminated, marker_wins=False, nearest=False):
    return locate_block(index, hunk, cursor, unterminated, marker_wins, nearest)[0]


def locate_block(index, hunk, cursor, unterminated, marker_wins=False, nearest=False):
    """Locate a hunk's old rows at or after the cursor. Return their start, or None and the reason.

    With several copies the line number has to name one of them. Without one
    a label or an end-of-file marker has to select a copy.
    `unterminated` tells whether the file lacks a final line break.
    `marker_wins` lets a marked old row select the last line of such a file
    against the line number. Otherwise that contradiction is refused.
    `nearest` takes the copy nearest to a line number that names none.
    """
    lines = index.lines
    block = [text for kind, text, _nl in hunk.ops if kind != "add"]
    if not block:
        if hunk.label is None:
            return min(max(hunk.hint, cursor), len(lines)) if hunk.hint <= len(lines) + 1 else None, "no_match"
        if not hunk.ops:
            return cursor, None
        return len(lines) if hunk.at_end or not lines else None, "no_match"
    marked = any(no_newline for _, _, no_newline in hunk.ops)
    if hunk.label is None and not marked:
        if nearest:
            return next(index.raw.blocks(block, cursor, hunk.hint), None), "no_match"
        # A near line number proves nothing.
        if hunk.hint >= cursor and lines[hunk.hint:hunk.hint + len(block)] == block:
            return hunk.hint, None
        starts = list(islice(index.raw.blocks(block, cursor), 2))
        return starts[0] if len(starts) == 1 else None, "ambiguous" if starts else "no_match"
    starts = list(index.raw.blocks(block, cursor))
    copies, last = len(starts), len(lines) - len(block)
    # Git marks the last old row if the file lacks a final line break, and the last
    # added row if the result does. Without a line number that selects the last line.
    if _marks_old_end(hunk.ops):
        selects = unterminated and (hunk.label is not None or marker_wins or hunk.hint not in starts)
    else:
        kind, _, no_newline = next((op for op in reversed(hunk.ops) if op[0] != "del"), ("del", "", False))
        selects = hunk.label is not None and kind == "add" and no_newline
    if selects and last in starts:
        starts = [last]
    elif hunk.label is None and copies > 1:
        starts = [hunk.hint] if hunk.hint in starts else []
    if hunk.label is not None:
        sites = narrow_sites(index, [(i, i + len(block)) for i in starts], hunk.label, hunk.at_end,
                             lambda site: changed_rows(hunk.ops, *site))
        if starts and not sites:
            return None, "label_mismatch"
        starts = [start for start, _ in sites] if len(sites) == 1 else []
    # Any other marker is wrong, or contradicts the line number or the label. It is
    # ignored if the old rows occur once. Otherwise no copy fits all the evidence.
    if not starts or (marked and copies > 1 and starts[0] != last):
        return None, "ambiguous" if copies else "no_match"
    return starts[0], None


def apply_patch_to_content(original_content: str | None, patch: str, *, marker_wins: bool = True) -> str | None:
    """Apply one file's unified diff to a string. None if it does not fit.

    Hunks are located by matching context and deletion lines, not by trusting
    `@@` line numbers (LLM diffs often get those wrong). If the same block
    occurs more than once, the `@@` start has to name one of the copies. A bare
    `@@` must identify a single place. Context must match exactly, so a
    wrong-context hunk returns None instead of rewriting the file with the
    diff's context text. So does a hunk whose added lines may already be there.

    In a file without a final line break, an old row marked as the end of the file
    selects the last copy against the line number. With `marker_wins=False`, as in
    `smartapply`, a hunk with that contradiction does not fit.
    """
    try:
        _refuse_cut_off(patch)
        return apply_exact(original_content, patch, marker_wins=marker_wins)
    except PatchError:
        return None


def apply_exact(original_content: str | None, patch: str, *, marker_wins: bool = False,
                nearest: bool = False) -> str | None:
    """Like apply_patch_to_content, but raise PatchError if the added rows may already be there.

    `nearest` takes the nearest of several copies if the line number names none.
    """
    edits = read_edit_blocks(patch, single_file=True)
    if edits is not None:
        return apply_edit_blocks(original_content or "", edits)
    content = original_content
    try:
        for section in _single_file_sections(patch, original_content):
            operation = _check_file_operation(content, section)
            if operation is not None:
                _, content = operation
                continue
            content = _apply_unified(content or "", section, exact_positions=False,
                                     marker_wins=marker_wins, nearest=nearest)
            if content is None:
                return None
    except PatchError as exc:
        if exc.reason == _ALREADY_THERE:
            raise
        return None
    return content or ""


_EDGE_NAME = re.compile(r"(\b[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*\b)", re.ASCII)


def _single_name_drift(expected, source):
    """A single name, possibly qualified, differs on a long context line.

    Changing a short name to a member expression can miss the character
    similarity threshold. Keep punctuation, spacing and all other names
    exact. This exception only applies *outside* an already unique match.
    """
    left, right = _EDGE_NAME.split(expected), _EDGE_NAME.split(source)
    if len(left) != len(right):
        return False
    changes = [i for i, (a, b) in enumerate(zip(left, right)) if a != b]
    if len(changes) != 1 or changes[0] % 2 == 0:
        return False
    i = changes[0]
    shared = "".join(left[:i] + left[i + 1:])
    return (len(re.sub(r"\s+", "", shared)) >= 32
            and _context_anchor_score(expected, source) >= 0.8)


def _independent_replacements(raw, ops):
    """Can each separate replacement be located by a unique deleted line?

    A single contiguous edit is already covered by _locate_hunk. When a
    generator groups several replacements in one hunk, require a substantial
    exact anchor for *each*, in addition to the unique, exact interior.
    """
    edits = 0
    changed = anchor = added = False
    for kind, text, _ in ops:
        if kind == "context":
            if changed:
                if not (anchor and added):
                    return False
                edits += 1
                changed = anchor = added = False
        else:
            changed = True
            added |= kind == "add"
            anchor |= kind == "del" and len(text.strip()) >= 12 and len(raw.positions.get(text, ())) == 1
    # Caller guarantees three context lines at both ends.
    return edits >= 2


def _unique_edge_position(index, ops, cursor):
    """Locate a hunk by exact source text, tolerating one outer context line.

    Only used by the opt-in CLI fallback. Never relax a deletion, an inner
    context line or a line immediately next to a change. Repeated interiors
    are ambiguous even if the header points to one of them.
    """
    if not ops or any(marker for _, _, marker in ops):
        return None
    lines = index.lines
    block = [text for kind, text, _ in ops if kind != "add"]
    if not block:
        return None

    def unique(rows):
        starts = list(islice(index.raw.blocks(rows), 2))
        return starts[0] if len(starts) == 1 else None

    pos = unique(block)
    if pos is not None:
        return pos if pos >= cursor else None
    if (len(block) < 6 or any(op[0] != "context" for op in ops[:3] + ops[-3:])
            or not any(op[0] != "context" for op in ops)
            or sum(bool(text.strip()) for text in block[1:-1]) < 3):
        return None
    inner = unique(block[1:-1])
    if inner is None or inner <= cursor or inner + len(block) > len(lines) + 1:
        return None
    start = inner - 1
    changed = [i for i in (0, len(block) - 1) if block[i] != lines[start + i]]
    if len(changed) != 1:
        return None
    i = changed[0]
    expected, source = block[i], lines[start + i]
    if min(len(expected.strip()), len(source.strip())) < 12 or max(len(source), len(expected)) > 1024:
        return None
    if not (_lines_match(expected, source) or _single_name_drift(expected, source)
            or _independent_replacements(index.raw, ops)):
        return None
    # Only the already-checked context is reconciled. The ordinary applier
    # still verifies every source line and preserves the original endings.
    ops[0 if i == 0 else -1][1] = source
    return start


def _grouped_context_position(index, ops, cursor, first, end):
    """Recover one omitted substring in context between separate replacements."""
    if min(first, len(ops) - end) < 3:
        return None
    lines, positions = index.lines, index.raw.positions

    def anchor(text):
        return len(text.strip()) >= 16 and len(positions.get(text, ())) == 1

    if not (any(anchor(text) for _, text, _ in ops[:first])
            and any(anchor(text) for _, text, _ in ops[end:])):
        return None
    # Each group must replace exactly one unique source row with at least
    # one nonblank line. Refuse insertions, deletions and interleaved edits.
    i = first
    while i < end:
        if ops[i][0] != "del" or not anchor(ops[i][1]):
            return None
        i += 1
        added = False
        while i < end and ops[i][0] == "add":
            added |= bool(ops[i][1].strip())
            i += 1
        if not added or ops[i][0] != "context":
            return None
        while i < end and ops[i][0] == "context":
            i += 1

    start = positions[ops[first][1]][0] - first
    if start < cursor:
        return None
    row = start
    mismatch = None
    for i, (kind, text, _) in enumerate(ops):
        if kind == "add":
            continue
        if row >= len(lines):
            return None
        if text != lines[row]:
            if (mismatch is not None or not first < i < end - 1
                    or any(op[0] != "context" for op in ops[i - 2:i + 3])):
                return None
            mismatch = i, lines[row]
        row += 1
    if mismatch is None:
        return None
    row, source = mismatch
    quoted = ops[row][1]
    if not len(quoted) < len(source) <= 1024:
        return None
    # Keep a substantial literal prefix and suffix. When they overlap,
    # leave at least eight characters before any trailing padding.
    cut = min(len(os.path.commonprefix((quoted, source))), len(quoted.rstrip()) - 8)
    if cut < 16 or len(quoted[:cut].lstrip()) < 16 or not source.endswith(quoted[cut:]):
        return None
    ops[row][1] = source
    return start


def _anchored_context_position(index, ops, cursor):
    """Reconcile one stale context row around well-anchored edits.

    This opt-in fallback uses line identity, never a similarity score or
    line-number hint. Each side must independently identify the same span.
    """
    if not ops or any(marker for _, _, marker in ops):
        return None
    lines = index.lines
    changes = [i for i, (kind, _, _) in enumerate(ops) if kind != "context"]
    if not changes:
        return None
    first, end = changes[0], changes[-1] + 1
    trailing = len(ops) - end
    if end - first != len(changes):
        return _grouped_context_position(index, ops, cursor, first, end)
    if min(first, trailing) < 2:
        return None
    edit = ops[first:end]
    removed = [s for kind, s, _ in edit if kind == "del"]
    if (not any(kind == "add" and text.strip() for kind, text, _ in edit)
            or any(kind != "del" for kind, _, _ in edit[:len(removed)])):
        return None
    block = [text for kind, text, _ in ops if kind != "add"]
    right = first + len(removed)
    skips = (0, 1, len(block) - 2, len(block) - 1)
    boundary = None
    if min(first, trailing) == 2:
        # A replacement near a file boundary can run out of context. Require
        # two exact rows on both sides, allowing only the opposite outermost
        # row to drift. Verify the boundary in the source, before any edits.
        if not removed or first == trailing:
            return None
        boundary = 0 if first == 2 else len(lines) - len(block)
        skips = (len(block) - 1,) if first == 2 else (0,)
        # Keep a literal prefix on the remaining edge. A stray brace in
        # place of a full context line is insufficient here.
        edge = skips[0]
        prefix = block[edge].lstrip()[:16]
        if (len(prefix) < 16 or len(block) > len(lines)
                or not lines[boundary + edge].lstrip().startswith(prefix)):
            return None
    # Only substantial rows can be anchors. A duplicate anywhere in the
    # file disqualifies that line.
    positions = {}
    for text in block:
        hits = index.raw.positions.get(text, ())
        if len(hits) == 1 and len(text.strip()) >= 16:
            positions[text] = hits[0]
    if removed and not any(s in positions for s in removed):
        return None

    matches = []
    for skip in skips:
        anchors = [j for j, s in enumerate(block) if j != skip and s in positions]
        if (len(anchors) < 3 or anchors[0] >= first or anchors[-1] < right
                or len({block[j] for j in anchors}) < 3):
            continue
        start = positions[block[anchors[0]]] - anchors[0]
        if boundary is not None and start != boundary:
            continue
        if not cursor <= start <= len(lines) - len(block):
            continue
        if [j for j, s in enumerate(block) if s != lines[start + j]] == [skip]:
            matches.append((start, skip))
    if len(matches) != 1:
        return None
    start, skip = matches[0]
    # No edits are synthesized. Replace only the mismatched context row
    # in the parsed hunk. The applier checks it again against the source.
    ops[skip if skip < first else skip - len(block)][1] = lines[start + skip]
    return start


def _apply_unified(original_content, patch, *, exact_positions, edge_context=False, anchored_context=False,
                   marker_wins=False, nearest=False, invented_row=False):
    mark = ""
    if _keeps_bom(original_content, patch):
        mark, original_content = original_content[0], original_content[1:]
    # The disk applier requires the declared position and reads '+' literally.
    # In-memory smartapply can relocate a hunk and defers ambiguous doubled '+'.
    parsed = _parse_hunks_detailed(patch, strict_headers=True, literal_plus=exact_positions, original=original_content)
    if parsed is None or parsed is _AMBIGUOUS or any(hunk.truncated for hunk in parsed):
        return None

    if _file_operation(patch) == "create":
        # A new file has one insertion point, whatever its old start line says.
        parsed = [h if any(kind != "add" for kind, _, _ in h.ops) else h._replace(hint=0) for h in parsed]
    literal_cr = _reads_cr(patch, original_content)
    rows = _Rows(_content_lines(original_content, literal_cr))
    parsed = [h._replace(ops=(without_blank_end(rows, h.ops) or (0, h.ops))[1]) for h in parsed]
    if invented_row:
        parsed = _without_invented_row(rows, parsed)
        if parsed is None:
            return None
    highest = 0

    def locate(index, hunk, cursor, unterminated):
        nonlocal highest
        ops = hunk.ops
        if exact_positions and hunk.label is None:
            pos = hunk.hint
            if not cursor <= pos <= len(index.lines):
                diagnostic_logger(logging.getLogger(__name__)).info("Hunk start index outside remaining file")
                return None
            marked = any(no_newline for _, _, no_newline in ops)
            if (marked and any(kind != "add" for kind, _, _ in ops)
                    and _find_block(index, hunk, cursor, unterminated) != pos):
                return None
        elif edge_context:
            quoted = [tuple(op) for op in ops]
            pos = _unique_edge_position(index, ops, cursor)
            if pos is None and anchored_context:
                pos = _anchored_context_position(index, ops, cursor)
            if pos is not None and hunk.label:
                old = sum(kind != "add" for kind, _, _ in ops)
                span = changed_rows(ops, pos, pos + old)
                pos = pos if narrow_sites(index, [(pos, pos + old)], hunk.label, hunk.at_end, lambda _: span) else None
            # The added rows are written as they are, so they must not use a name from before a rename.
            if pos is not None and _current_names(index, quoted, _rows_from(quoted, pos)):
                return None
        else:
            if _is_above(index, hunk, cursor, highest):
                raise PatchError("The line numbers are out of order", "ambiguous")
            if hunk.label is None:
                highest = max(highest, hunk.hint)
            pos = _find_block(index, hunk, cursor, unterminated, marker_wins, nearest)
        return pos

    text = _replay_hunks(original_content, parsed, literal_cr, locate)
    return None if text is None else mark + text


def _keeps_bom(original, patch):
    """A file keeps its byte order mark as its first character, unless a row of the patch has one."""
    return original.startswith("\ufeff") and not re.search("[\r\n][-+ ]\ufeff", patch)


def _is_above(index, hunk, cursor, highest):
    """Whether the line number of a hunk tells that its place is above the end of the hunk before it, at the cursor.

    Then a later copy of its rows is another place. `highest` is the highest line number so far.
    """
    block = [text for kind, text, _ in hunk.ops if kind != "add"]
    if hunk.label is not None or not block:
        return False
    if hunk.hint < cursor and index.lines[hunk.hint:hunk.hint + len(block)] == block:
        return True
    return hunk.hint < highest and next(index.raw.blocks(block), cursor) < cursor


def without_blank_end(rows, ops):
    """Leave out blank context rows at the end of a hunk which are past the end of the file.

    Models copy them from the prompt. Drop the fewest, so that the other old rows end at the last line.
    Return where those start and the operations. None if the hunk fits as it is, or not even then.
    """
    def old(ops):
        return [text for kind, text, _ in ops if kind != "add"]

    for end in range(len(ops) - 1, 0, -1):
        kind, text, no_newline = ops[end]
        if kind != "context" or text.strip(BLANK) or no_newline:
            return None
        kept = old(ops[:end])
        start = len(rows.rows) - len(kept)
        if start < 0 or not any(row.strip(BLANK) for row in kept) or rows.rows[start:] != kept:
            continue
        if next(rows.blocks(old(ops)), None) is not None or next(rows.blocks(kept)) != start:
            return None
        return start, ops[:end]
    return None


def drop_restated_row(ops, new_count):
    """Drop a last added row that only restates the newline status of a kept one.

    Git's "last line loses its trailing newline" pattern is canonically
    a del/add pair with identical text plus "\\ No newline" markers.
    Sloppy diffs write the old copy as *context* instead, leaving a
    trailing `+<line>` that duplicates the last context line. The final
    op has to be such a no-newline add restating the last context line
    across only deletions, and the @@ header's new-line count has to confirm
    the collapsed reading (one line fewer than the literal reading).
    (Mirrors the same rule in the JS sibling; P3.)
    """
    if new_count is None or not ops or ops[-1][0] != "add" or not ops[-1][2]:
        return
    above = next((k for k in reversed(range(len(ops) - 1)) if ops[k][0] != "del"), None)
    if (above is not None and above < len(ops) - 2 and ops[above][0] == "context" and ops[above][1] == ops[-1][1]
            and new_count == sum(op[0] != "del" for op in ops) - 1):
        ops.pop()


def _replay_hunks(original_content, parsed, literal_cr, locate=None):
    """Replay checked operations against one source snapshot, preserving its line endings.

    Each hunk starts at its hint, unless `locate` has to find its place.
    """
    lines = _content_lines(original_content, literal_cr)
    index = _Index(lines)
    endings = _source_endings(original_content, lines, literal_cr)
    # Whether the assembled output ends without a trailing newline is a
    # property of the last line emitted, mirroring applyPatchToFile in the
    # JS sibling: true when that added line carries a "\ No newline" marker (see
    # _drops_newline), or when it is the original's own last line carried over
    # verbatim and the original itself had no trailing newline.
    original_no_trailing = bool(original_content) and not original_content.endswith("\n" if literal_cr else ("\n", "\r"))
    new_lines = []
    ends_without_newline = False

    def push_original(start, end):
        nonlocal ends_without_newline
        if start < end:
            new_lines.extend(map(add, lines[start:end], endings[start:end]))
            ends_without_newline = end == len(lines) and original_no_trailing

    cursor = 0
    for hunk in parsed:
        hint, ops, new_count = hunk[:3]
        drop_restated_row(ops, new_count)
        pos = locate(index, hunk, cursor, original_no_trailing) if locate else hint
        if pos is None:
            return None
        drops_newline = _drops_newline(ops, original_no_trailing)
        push_original(cursor, pos)
        idx = removed_start = pos
        added = 0
        for kind, text, no_newline in ops:
            if kind == "add":
                source = min(removed_start + added, idx - 1) if idx > removed_start else max(0, idx - 1)
                new_lines.append(text + endings[source])
                added += 1
                ends_without_newline = bool(no_newline) and drops_newline
                continue
            if idx >= len(lines) or lines[idx] != text:
                label = "Context" if kind == "context" else "Removal"
                actual = lines[idx] if idx < len(lines) else "<EOF>"
                diagnostic_logger(logging.getLogger(__name__)).info(
                    "%s line mismatch. Expected: %s Got: %s", label, text, actual
                )
                return None
            if kind == "context":
                push_original(idx, idx + 1)
                if no_newline:
                    ends_without_newline = original_no_trailing
                removed_start, added = idx + 1, 0
            elif added:
                removed_start, added = idx, 0
            idx += 1
        if locate:
            _refuse_repeated(index, ops, pos)
        cursor = idx
    push_original(cursor, len(lines))
    return _join_output(new_lines, ends_without_newline, literal_cr)


def _edit_body(line):
    return line.strip(" \t").rstrip(";")


def _shape(line):
    """Rows with the same shape differ at most in their names."""
    return _IDENT_RE.sub("\0", _edit_body(line))


def _has_text(line):
    return re.search("[A-Za-z0-9]", line) is not None


def _indent(line):
    return line[:len(line) - len(line.lstrip(" \t"))]


def _indent_shift(pairs):
    """The one change of indentation that turns rows of a hunk into rows of the file, or None.

    For example, moving eight leading spaces to twelve adds four spaces to
    each inserted row. It returns None for a row that it does not fit.
    """
    used = [(_indent(text), _indent(line)) for text, line in pairs if _edit_body(text)]
    old, new = used[0] if used else map(_indent, pairs[0])
    while old and new and old[-1] == new[-1]:
        old, new = old[:-1], new[:-1]

    def shift(text):
        if not text:
            return ""
        return new + text[len(old):] if text.startswith(old) else None

    fits = all(quoted.startswith(old) and new + quoted[len(old):] == actual for quoted, actual in used)
    return shift if fits else None


def _count_fits(index, old):
    """For each start, how many old rows are there. A row with many copies tells nothing."""
    fits = Counter()
    for i, (_, text) in enumerate(old):
        rows = index.bodies.positions.get(_edit_body(text), ()) if _has_text(text) else ()
        if len(rows) <= 32:
            fits.update(row - i for row in rows)
    return fits


# A row with more new names than this is other code, not renamed code.
_MAX_RENAMED = 2


# The three functions below place a drifted hunk. They return the file row of each
# operation, the change of indentation and all places that were compared, or None. The
# row of an added line is the one it goes above. A stale context row has None.

def _renamed_site(index, hunk, cursor):
    """Find a hunk whose context differs only by renamed names.

    A name has one new name, but can also stay in some places, such as a key. The
    fewest new names win. A hunk with separate changes has to use such a name in an
    added row.
    """
    ops = hunk.ops
    found, places = _renamed_copies(index, hunk, cursor)
    if len(found) != 1:
        return None
    at, _, shift, names = found[0]
    changed = [i for i, (kind, _, _) in enumerate(ops) if kind != "context"]
    if len(changed) <= changed[-1] - changed[0] and not any(
            word in names for kind, text, _ in ops if kind == "add" for word in _IDENT_RE.findall(text)):
        return None
    return _rows_from(ops, at), shift, places


def _renamed_copies(index, hunk, cursor):
    """All sites of `_renamed_site` with the fewest renamed words, and their first changed rows."""
    ops = hunk.ops
    old = [(kind, text) for kind, text, _ in ops if kind != "add"]
    if all(kind != "context" for kind, _ in old):
        return [], []
    bodies = index.bodies
    wanted = [_edit_body(text) for _, text in old]
    shapes = [_shape(text) for _, text in old]
    found = []

    def renaming(start):
        """The new names that turn every stale context row into the row of the file, or None."""
        names, sources = {}, {}
        for i, (kind, text) in enumerate(old):
            # A stale row which still exists elsewhere was moved or copied, not renamed.
            if bodies.rows[start + i] != wanted[i] and (kind == "del" or wanted[i] in bodies.positions):
                return None
            for word, name in zip(_IDENT_RE.findall(text), _IDENT_RE.findall(index.lines[start + i])):
                if sources.setdefault(name, word) != word or name != word and names.setdefault(word, name) != name:
                    return None
        return names if len(names) <= _MAX_RENAMED else None

    for start in sorted(_count_fits(index, old)):
        if (start < cursor or start + len(old) > len(index.lines)
                or any(_shape(index.lines[row]) != shape for row, shape in enumerate(shapes, start))):
            continue
        names = renaming(start)
        if names is None:
            continue
        shift = _indent_shift([(text, index.lines[start + i]) for i, (_, text) in enumerate(old)])
        if shift:
            found.append((start, start + len(old), shift, names))
    fewest = min((len(names) for *_, names in found), default=0)
    found = [site for site in found if len(site[3]) == fewest]
    places = [changed_rows(ops, *site[:2])[0] for site in found]
    if hunk.label is not None:
        found = narrow_sites(index, found, hunk.label, hunk.at_end, lambda site: changed_rows(ops, *site[:2]))
    return found, places


def _changed_elsewhere(index, ops, start):
    """Whether the old rows fit another place apart from `start` better, though its rows only resemble the deleted ones.

    Then those were changed there, and the rows at `start` are another copy.
    """
    old = [(kind, text) for kind, text, _ in ops if kind != "add"]
    fits = _count_fits(index, old)
    here = max((count for at, count in fits.items() if abs(at - start) < len(old)), default=0)
    keys = index.keys.rows

    def resembles(at):
        return all(kind == "context" or _similar(_rename_key(text), keys[row] if 0 <= row < len(keys) else "")
                   for row, (kind, text) in enumerate(old, at))

    return any(count > here and abs(at - start) >= len(old) and resembles(at) for at, count in fits.items())


def _named_elsewhere(index, hunk, rows):
    """Whether the line number names another place where every old row resembles the one there.

    At least one of them has to differ only in its names. Then the rows that fit can be
    another copy, and the target has changed. A line number never selects a place here.
    """
    old = [text for kind, text, _ in hunk.ops if kind != "add"]
    if hunk.label is not None or not old:
        return False
    change = next(k for k, op in enumerate(hunk.ops) if op[0] != "context")
    start = rows[change] - change
    wanted, keys = list(map(_rename_key, old)), index.keys.rows

    def resembles(at):
        end = at + len(old)
        return (0 <= at and end <= len(keys) and all(map(_similar, wanted, keys[at:end]))
                and any(_has_text(text) and _shape(text) == _shape(line)
                        for text, line in zip(old, index.lines[at:end])))

    # Models miscount lines by about this much.
    return any(abs(at - start) > len(old) and resembles(at) for at in range(hunk.hint - 3, hunk.hint + 4))


def _similar(left, right):
    """Whether two keys are alike enough to pair a changed row with its old text."""
    if left == right:
        return True
    return (min(len(left), len(right)) >= 4 and max(len(left), len(right)) <= _MAX_SCORED_LENGTH
            and difflib.SequenceMatcher(None, left, right, autojunk=False).ratio() > _IDENT_PAIR_MIN)


_CLOSER = re.compile(r"[ \t})\]]*[;,]?")


def _in_other_block(index, ops, first, last, start, end):
    """Whether the context above an edit belongs to another block than its place, the rows from `start` to `end`.

    Then a quoted row is in the file once, and its block ends before that place. Any other context row
    near the place, on its own side of the edit, outweighs that. `first` and `last` are the outer changed
    rows of the hunk.
    """
    lines, here = index.lines, len(_indent(index.lines[start]))
    found = False
    for k, (kind, text, _) in enumerate(ops):
        if kind != "context" or not _has_text(text) or _is_ellipsis(text):
            continue
        rows = index.keys.positions.get(_rename_key(text), ())
        reach = 2 * (first - k if k < first else k - last) + 3
        near = any(0 < (start - row if k < first else row - end + 1) <= reach for row in rows)
        # Near the place, only the head of a block is certain to be another one.
        if k < first and len(rows) == 1 and rows[0] < start and (not near or len(_indent(lines[rows[0]])) < here):
            limit = min(len(_indent(lines[rows[0]])), here - 1)
            if any(not _CLOSER.fullmatch(line) and len(_indent(line)) <= limit for line in lines[rows[0] + 1:start]):
                found = True
                continue
        if near:
            return False
    return found


def _replacement_site(index, hunk, cursor):
    """Locate one contiguous edit by its deleted rows. Context only breaks ties."""
    lines, ops = index.lines, hunk.ops
    changed = [i for i, (kind, _, _) in enumerate(ops) if kind != "context"]
    first, last = changed[0], changed[-1]
    if len(changed) != last + 1 - first:
        return None
    removed = [text for kind, text, _ in ops if kind == "del"]
    # Ignore outer indentation and a trailing semicolon on deletions. Internal
    # whitespace can be significant (e.g. inside a string literal).
    candidates = list(islice(index.bodies.blocks([_edit_body(text) for text in removed], cursor), 33))
    if not 1 <= len(candidates) <= 32:
        return None

    def known(rows):
        """A context row which is nowhere in the file cannot confirm any candidate."""
        keys = [_rename_key(text) for _, text, _ in rows if not _is_ellipsis(text)]
        return [key for key in keys if key and key in index.keys.positions]

    def confirmations(contexts, start, end):
        count = 0
        for key in contexts:
            hits = index.keys.between(key, start, end)
            if hits:
                count += 1
                start = hits[0] + 1
        return count

    start = candidates[0]
    if len(candidates) > 1:
        above, below = known(ops[:first]), known(ops[last + 1:])
        scores = [confirmations(above, cursor, i)
                  + confirmations(below, i + len(removed), len(lines)) for i in candidates]
        tied = [i for i, score in zip(candidates, scores) if score == max(scores)]
        if len(tied) > 1:  # A literal copy outranks those with another indentation.
            tied = [i for i in tied if lines[i:i + len(removed)] == removed]
        if len(tied) != 1:
            return None
        start = tied[0]
    if (_changed_elsewhere(index, ops, start - first)
            or _in_other_block(index, ops, first, last, start, start + len(removed))):
        return None
    # The context must not contradict the label.
    sites = [(i, i + len(removed)) for i in candidates]
    site = start, start + len(removed)
    if hunk.label is not None and site not in narrow_sites(index, sites, hunk.label, hunk.at_end):
        return None
    shift = _indent_shift(list(zip(removed, lines[slice(*site)])))
    if shift is None:
        return None
    rows = [None] * len(ops)
    at = start
    for k in range(first, last + 1):
        rows[k] = at
        at += ops[k][0] == "del"
    # Context right beside the edit still counts where it is intact.
    for k, row in zip(range(first - 1, -1, -1), range(start - 1, -1, -1)):
        if lines[row] != ops[k][1]:
            break
        rows[k] = row
    for k, row in zip(range(last + 1, len(ops)), range(at, len(lines))):
        if lines[row] != ops[k][1]:
            break
        rows[k] = row
    return rows, shift, candidates


def _align_context(keys, ops, cursor, backwards):
    """Align context in one direction. Record the boundary of each addition."""
    rows = [None] * len(ops)
    pending = []
    contexts = matched = 0
    last = len(keys.rows) if backwards else cursor - 1
    for k in reversed(range(len(ops))) if backwards else range(len(ops)):
        kind, text, _ = ops[k]
        if kind == "add":
            pending.append(k)
            continue
        if _is_ellipsis(text):
            continue
        contexts += 1
        low, high = (cursor, last) if backwards else (last + 1, len(keys.rows))
        best = keys.best_match(_rename_key(text), low, high, _CONTEXT_ANCHOR_MIN,
                               backwards=backwards, inclusive=True)
        if best is None:
            continue
        matched += 1
        rows[k] = last = best
        for add in pending:
            rows[add] = last + backwards
        pending = []
    if not matched or matched * 2 < contexts:
        return None
    for add in pending:
        rows[add] = last + (not backwards)
    return rows


def _insertion_site(index, hunk, cursor):
    """Place additions beside the file's own context rows, if both directions agree."""
    ops = hunk.ops
    added = [k for k, op in enumerate(ops) if op[0] == "add"]
    rows = _align_context(index.keys, ops, cursor, False)
    reverse = rows and _align_context(index.keys, ops, cursor, True)
    if not reverse or any(rows[k] != reverse[k] for k in added):
        return None

    def holds(k, step):
        """A context row right beside the added ones must hold them in place. Two ways to pair it prove nothing."""
        row = rows[k]
        while 0 <= k < len(ops) and ops[k][0] == "add":
            k += step
        return 0 <= k < len(ops) and rows[k] is not None and rows[k] == reverse[k] and row == rows[k] + (step < 0)

    if not all(holds(k, -1) or holds(k, 1) for k in added):
        return None
    if _changed_elsewhere(index, ops, rows[added[0]] - added[0]):
        return None
    return rows, lambda text: text, [rows[added[0]]]


def _pair_context(index, ops, placed):
    """Pair the old rows with file rows, from the changes outwards.

    A row which was matched far from its neighbours belongs to other code. It is
    paired again or left out.
    """
    keys = index.keys
    rows = [None if op[0] == "context" else row for op, row in zip(ops, placed)]
    for step in (1, -1):
        at, reach = None, 3
        for k in range(len(ops))[::step]:
            kind, text = ops[k][:2]
            if kind != "context":
                at, reach = placed[k] + (-1 if step < 0 else kind == "del"), 3
                continue
            if at is None:
                continue
            if rows[k] is None and placed[k] is not None and abs(placed[k] - at) <= reach:
                rows[k] = placed[k]
            if rows[k] is None and 0 <= at < len(keys.rows) and _has_text(text):
                low, high = (at, at + reach + 1) if step > 0 else (at - reach, at + 1)
                rows[k] = keys.best_match(_rename_key(text), max(0, low), min(high, len(keys.rows)),
                                          _IDENT_PAIR_MIN, backwards=step < 0)
            if rows[k] is None:
                reach += 1
            else:
                at, reach = rows[k] + step, 3
    return rows


_LEAD = re.compile(r"(?:\.|->|::|-)\Z")
_KEY = re.compile(r"[ \t]*:(?!:)")
_TAIL = re.compile(r"=(?![=>])|-")


def _uses(text):
    """The words of a row, each as (word, use). The use adds the signs that tell how it is used.

    It can be a member (`.word`), a key or keyword argument (`word:`, `word=`), beside a
    dash or a whole string. A rename can leave one of these uses alone.
    """
    found = []
    for match in _IDENT_RE.finditer(text):
        word, (start, end) = match[0], match.span()
        before = text[start - 1:start]
        quoted = before != "" and before in "\"'`" and text[end:end + 1] == before
        lead = None if quoted else _LEAD.search(text[max(0, start - 2):start])
        tail = ":" if _KEY.match(text, end + quoted) else (_TAIL.match(text, end) or [""])[0]
        found.append((word, ('"' if quoted else lead[0] if lead else "") + word + tail))
    return found


def _current_names(index, ops, placed):
    """The names that the added rows need where the file has renamed some since the diff was made.

    The file rows which hold the old rows are the evidence, for each use of a name on its
    own. A use without an entry keeps its name. One name is certain. With none or several,
    the evidence does not settle it.
    """
    lines = index.lines
    uses = [_uses(op[1]) for op in ops]
    added, removed = ([use for op, row in zip(ops, uses) if op[0] == kind for use in row] for kind in ("add", "del"))
    old = {word for op, row in zip(ops, uses) if op[0] != "add" for word, _ in row}

    def there(row):
        return lines[row] if row is not None and 0 <= row < len(lines) else None

    # A removed row that is still in the file shows its own names.
    literal = {use for op, row, at in zip(ops, uses, placed)
               if op[0] == "del" and _edit_body(op[1]) == _edit_body(there(at) or "") for _, use in row}
    wanted = {use: word for word, use in added if word in old and use not in literal}
    if not wanted:
        return {}
    seen = {}

    def note(use, word, name):
        seen.setdefault(use, (word, set()))[1].add(name)

    rows = _pair_context(index, ops, placed)
    for op, before, row in zip(ops, uses, rows):
        if op[0] == "add" or there(row) is None:
            continue
        after = _uses(lines[row])
        keys = {use for _, use in after}
        for i, (word, use) in enumerate(before):
            if len(before) == len(after):
                note(use, word, after[i][0])
            elif use in keys:
                note(use, word, word)
    at = [row for row in rows if row is not None]
    first = max(0, min(at))
    last = max(first, *at)
    inside = [use for line in lines[first:last + 1] for use in _uses(line)]
    sides = [list(map(_uses, side)) for side in (lines[max(0, first - 40):first][::-1], lines[last + 1:last + 41])]
    near = inside + [use for side in sides for row in side for use in row]
    near_words, near_uses = {word for word, _ in near}, {use for _, use in near}
    removed_words, added_words = ({word for word, _ in side} for side in (removed, added))

    def spreads(use, name):
        """Whether the next use of either name, above and below, shows the new one.

        Other code nearby can still use the old name.
        """
        following = [next((row for row in side if any(key == use or word == name for word, key in row)), None)
                     for side in sides]
        found = [row for row in following if row is not None]
        return bool(found) and all(key != use for row in (inside, *found) for _, key in row)

    names = {}
    for use, word in wanted.items():
        own = use in seen
        found = seen[use][1] if own else {name for other, targets in seen.values() if other == word for name in targets}
        nearby = use in near_uses if own else word in near_words
        name = next(iter(found)) if len(found) == 1 else None
        # The changed rows can ask for the new name themselves.
        if name == word or name in removed_words - added_words or nearby and not found:
            continue
        if name is not None and (not nearby or own and spreads(use, name)):
            names[use] = {name}
        else:
            names[use] = found | {word} if nearby else found
    return names


def _rows_from(ops, row):
    """The file row of each operation if its old rows begin at `row`. An added row has that of the next old one."""
    rows = []
    for op in ops:
        rows.append(row)
        row += op[0] != "add"
    return rows


def _rename_uses(text, names, renamed):
    """Write the new names, which are all certain, into an added row. Collect those that differ in `renamed`."""
    uses = iter(_uses(text))

    def current(_):
        word, use = next(uses)
        name = next(iter(names.get(use, (word,))))
        if name != word:
            renamed[word, name] = None
        return name

    return _IDENT_RE.sub(current, text)


# A reply with a hunk at more offsets than this is only compared as it is written.
_MAX_OFFSETS = 8


def row_check(index, ops):
    """Return a function that checks a row of a model's reply against an added row of one hunk.

    It takes the number of the operation, the row of the reply, the file row where the
    run of changes with that operation begins, and the form in which to compare rows.
    """
    above, runs, known = _rows_from(ops, 0), [], {}
    for k, op in enumerate(ops):
        runs.append(runs[k - 1] if k and op[0] != "context" and ops[k - 1][0] != "context" else k)

    def allows(k, line, start, key):
        top, text = start - above[runs[k]], ops[k][1]
        same = key(text) == key(line)
        if top not in known:
            if len(known) == _MAX_OFFSETS:
                return same
            placed = [None if op[0] == "context" else top + row for op, row in zip(ops, above)]
            known[top] = _current_names(index, ops, placed)
        names, old, new = known[top], _uses(text), _IDENT_RE.findall(line)
        if len(old) != len(new):
            return same
        return (all(name in names.get(use, (word,)) for (word, use), name in zip(old, new))
                and (same or key(_IDENT_RE.sub("\0", text)) == key(_IDENT_RE.sub("\0", line))))

    return allows


class Drifted(NamedTuple):
    """The place of a drifted hunk.

    `ops` keeps the file's own rows between the changes, never the stale context. `rows`
    holds the file row of each operation of the hunk, `names` each word that was rewritten.
    """

    start: int
    end: int
    rows: list
    ops: list
    names: list
    places: list


UNCLEAR = object()


def place_drifted(index, hunk, cursor):
    """Place the changed rows of one drifted hunk at or after the cursor.

    Return a Drifted, None without a place, or UNCLEAR if the evidence does not settle
    the names. Raise PatchError if the added rows may already be there.
    """
    lines = index.lines
    if _already_applied(index, hunk.ops):
        raise _already_there()
    locate = _replacement_site if any(kind == "del" for kind, _, _ in hunk.ops) else _insertion_site
    site = _renamed_site(index, hunk, cursor) or locate(index, hunk, cursor)
    if site is None or _named_elsewhere(index, hunk, site[0]):
        return None
    names = _current_names(index, hunk.ops, site[0])
    if any(len(known) != 1 for known in names.values()):
        return UNCLEAR
    # Keep the file's own rows between the changes, never the stale context.
    rows, shift, places = site
    ops, renamed = [], {}
    start = None
    for (kind, text, _), row in zip(hunk.ops, rows):
        if kind == "context":
            continue
        if start is None:
            start = cursor = row
        ops.extend(["context", line, False] for line in lines[cursor:row])
        cursor = max(cursor, row)
        if kind == "del":
            ops.append([kind, lines[cursor], False])
            cursor += 1
            continue
        text = shift(text)
        if text is None:
            return None
        ops.append([kind, _rename_uses(text, names, renamed), False])
    if hunk.label is not None and not narrow_sites(index, [(start, cursor)], hunk.label, hunk.at_end):
        return None
    held = [row for op, row in zip(hunk.ops, rows) if op[0] == "context" and row is not None]
    top, end = min([start, *held[:1]]), max([cursor, *(row + 1 for row in held[-1:])])
    if _added_between(index, hunk.ops, top, end):
        raise _already_there()
    above, below = ([("context", line, False) for line in lines[i:j]] for i, j in ((top, start), (cursor, end)))
    _refuse_repeated(index, [*above, *ops, *below], top)
    return Drifted(start, cursor, rows, ops, list(renamed), places)


def drift_copies(index, hunk, cursor):
    """The places that a drifted hunk fits equally well, as the rows of its first old row.

    Empty unless there are several. They explain a refusal and never authorize an edit.
    """
    ops, lines = hunk.ops, index.lines
    old = [(kind, text) for kind, text, _ in ops if kind != "add"]
    changed = [k for k, op in enumerate(ops) if op[0] != "context"]
    first = changed[0]
    found, places = _renamed_copies(index, hunk, cursor)
    if len(found) > 1:
        return [row - first for row in places]
    if changed[-1] - first >= len(changed):
        return []
    removed = [_edit_body(text) for kind, text, _ in ops if kind == "del"]

    def beside(row, i):
        return (0 <= i < len(old) and 0 <= row < len(lines) and _has_text(old[i][1])
                and _edit_body(old[i][1]) == index.bodies.rows[row])

    if removed:
        starts = [max(0, row - first) for row in index.bodies.blocks(removed)]
    else:
        # At least half of the context has to be there, and a row next to the added ones.
        fits = _count_fits(index, old)
        best = max(fits.values(), default=0)
        starts = [] if best * 2 < sum(_has_text(text) for _, text in old) else [
            start for start, count in fits.items() if start >= 0 and count == best
            and (beside(start + first - 1, first - 1) or beside(start + first, first))]
    return sorted(starts) if len(starts) > 1 else []


def _site_by_number(index, hunk):
    """The changed rows of a hunk whose old rows are exactly where its line number says, or None."""
    ops = hunk.ops
    old = [text for kind, text, _ in ops if kind != "add"]
    if hunk.label is not None or not old or index.lines[hunk.hint:hunk.hint + len(old)] != old:
        return None
    _refuse_repeated(index, ops, hunk.hint)
    start, end = changed_rows(ops, hunk.hint, hunk.hint + len(old))
    changed = [k for k, op in enumerate(ops) if op[0] != "context"]
    return Drifted(start, end, [], ops[changed[0]:changed[-1] + 1], [], [hunk.hint])


def apply_drifted(original_content: str, patch: str) -> str | None:
    """Like apply_changes_only, but raise PatchError if the added rows may already be there."""
    edits = read_edit_blocks(patch, single_file=True)
    if edits is not None:
        return apply_edit_blocks(original_content, edits)
    # Only the strict applier tracks which emitted line an EOF marker annotates.
    if "\\ No newline at end of file" in _split_lines(patch):
        return None
    if _keeps_bom(original_content, patch):
        text = apply_drifted(original_content[1:], patch)
        return None if text is None else original_content[0] + text
    parsed = _parse_hunks_detailed(patch, strict_headers=False, original=original_content)
    if not parsed or parsed is _AMBIGUOUS:
        return None

    literal_cr = _reads_cr(patch, original_content)
    index = _Index(_content_lines(original_content, literal_cr))
    placed = []
    cursor = highest = 0
    for hunk in parsed:
        if all(kind == "context" for kind, _, _ in hunk.ops):
            continue
        numbered = hunk.label is None
        # Hunks can share context rows. The place that the line number names exactly is always the right one.
        site = _site_by_number(index, hunk) or place_drifted(index, hunk, 0 if numbered and hunk.hint < highest else cursor)
        if site is None or site is UNCLEAR or site.start < cursor:
            return None
        if numbered:
            highest = max(highest, hunk.hint)
        placed.append(_Hunk(site.start, site.ops))
        cursor = site.end
    text = _replay_hunks(original_content, placed, literal_cr)
    if original_content.endswith("\n" if literal_cr else ("\n", "\r")):
        return text
    return re.sub(r"\n\Z" if literal_cr else r"(?:\r\n|[\r\n])\Z", "", text)


def apply_changes_only(original_content: str | None, patch: str) -> str | None:
    """Apply only the diff's '+' and '-' lines. None if that is not safe.

    Each hunk needs a place which its context fits apart from consistently
    renamed names, a contiguous deletion block with a unique best site, or for a
    pure insertion the same boundary when its context is aligned in both
    directions. The added lines inherit the indentation and the renamed names.
    Matched context always comes from the original file.
    """
    try:
        return apply_drifted(original_content or "", patch)
    except PatchError:
        return None


def _change_spec(patch):
    """Return (deletions, additions, context lines), None, or `_AMBIGUOUS`."""
    parsed = _parse_hunks(patch, strict_headers=False)
    if parsed is None or parsed is _AMBIGUOUS:
        return parsed
    dels = []
    adds = []
    contexts = []
    for _hint, ops in parsed:
        for kind, text in ops:
            if kind == "del":
                dels.append(text)
            elif kind == "add":
                adds.append(text)
            elif not _is_ellipsis(text):
                contexts.append(text)
    return dels, adds, contexts


def _change_key(line):
    """Allow formatting and quote drift on named edits."""
    return _trivial_key(line).replace('"', "'")


def _model_deletions(hunks, old):
    present = set(old)
    positions = {}
    for i, line in enumerate(old):
        key = _change_key(line)
        positions[key] = -1 if key in positions else i
    for hint, ops in hunks:
        old_side = [(kind, text) for kind, text in ops if kind != "add"]
        has_context = any(kind == "context" for kind, _text in old_side)
        for i, (kind, text) in enumerate(old_side):
            if kind != "del":
                continue
            deletion = text
            key = _change_key(text)
            if text not in present and positions.get(key, -1) >= 0:
                deletion = old[positions[key]]
            elif key not in positions:
                # A missing '-' can still name a file line beside unique
                # hunk context. Conflicting anchors leave it unresolved.
                candidates = set()
                for offset in (-1, 1):
                    j = i + offset
                    if not 0 <= j < len(old_side):
                        continue
                    neighbor, context = old_side[j]
                    if neighbor == "context" and context.strip(_JS_BLANK):
                        anchor = positions.get(_change_key(context), -1)
                        if anchor >= 0:
                            candidates.add(anchor - offset)
                # A context-free hunk can identify a close spelling at its header.
                if not has_context:
                    candidates.add(hint + i)
                if len(candidates) == 1:
                    index = candidates.pop()
                    min_score = 0.8 if has_context else 0.91
                    if 0 <= index < len(old) and (
                        key.lower() == _change_key(old[index]).lower()
                        or _context_anchor_score(text, old[index]) >= min_score
                    ):
                        deletion = old[index]
            yield deletion


# Different lines of code often score above 0.5. From 0.8 a line can stand for another one.
_LOOKALIKE = 0.7


def _without_invented_row(rows, hunks):
    """Leave out the only deleted row of a patch that the file does not have, or return None.

    Models invent one inside a block that they replace. It has to stand between two deleted
    rows that are neighbors in the file, so nothing can be left there, and no row of the file
    may resemble it. The other old rows of its hunk have to be in exactly one place.
    """
    missing = [(n, at) for n, hunk in enumerate(hunks) for at, (kind, text, _) in enumerate(hunk.ops)
               if kind == "del" and text not in rows.positions]
    if len(missing) != 1:
        return None
    [(n, at)] = missing
    ops = hunks[n].ops
    _, text, no_newline = ops[at]
    above = [op for op in ops[:at] if op[0] != "add"]
    below = [op for op in ops[at + 1:] if op[0] != "add"]
    if no_newline or not above or not below or above[-1][0] != "del" or below[0][0] != "del":
        return None
    if len(list(islice(rows.blocks([op[1] for op in above + below]), 2))) != 1:
        return None
    key = _rename_key(text)
    if not 4 <= len(key) <= _MAX_SCORED_LENGTH:  # Too short or too long to compare.
        return None
    if _Rows(map(_rename_key, rows.rows)).best_match(key, 0, len(rows.rows), _LOOKALIKE) is not None:
        return None
    return [*hunks[:n], hunks[n]._replace(ops=[*ops[:at], *ops[at + 1:]]), *hunks[n + 1:]]


def _apply_without_invented_row(original, patch):
    """What an exact patch makes of a file if its invented row is left out, or None.

    Nothing confirms that the row was a mistake, so this can only check a repair.
    """
    try:
        sections = _single_file_sections(patch, original)
        if len(sections) != 1 or _check_file_operation(original, sections[0]) is not None:
            return None
        return _apply_unified(original or "", sections[0], exact_positions=False, invented_row=True)
    except PatchError:
        return None


def llm_output_respects_diff(original: str | None, updated: str | None, patch: str) -> bool:
    """Check a model rewrite against a parseable diff's +/- line allowances.

    Surviving lines keep their text and relative order. Fuzzy matching only
    applies to lines the diff adds or deletes. An added line follows a renamed name
    as far as the old lines around it show the new one. A deleted line that the file
    never had is excused only if the rest is exact. Malformed hunks still use the
    separate collapse guard.
    """
    if updated is None:
        return False
    hunks = _parse_hunks(patch, strict_headers=False, original=original)
    if not hunks or hunks is _AMBIGUOUS:
        return True
    literal_cr = _reads_cr(patch, original)
    old = _content_lines(original or "", literal_cr)
    new = _content_lines(updated, literal_cr)
    try:
        clean = apply_exact(original, patch)
    except PatchError:
        return False  # No reply shows whether the file wants the added lines once more.
    if clean is not None:
        return _content_lines(clean, literal_cr) == new
    rebuilt = _apply_without_invented_row(original, patch)
    if rebuilt is not None and _content_lines(rebuilt, literal_cr) == new:
        return True

    deletions = Counter(_model_deletions(hunks, old))
    return _is_plus_minus_edit(old, new, deletions, [ops for _hint, ops in hunks])


def _is_plus_minus_edit(old, new, deletions, hunks):
    """Whether `new` is `old` without the deletions and with the added rows of the hunks.

    An added row can have the names that the file uses now, and must have them where
    that is certain.
    """
    index = _Index(old)
    # Added rows by their text and by their shape, the next one last.
    additions, waiting = [], defaultdict(list)

    def forms(text):
        return _change_key(text), "shape " + _change_key(_IDENT_RE.sub("\0", text))

    for ops in hunks:
        allows = row_check(index, ops)
        additions.extend((allows, k, text) for k, (kind, text) in enumerate(ops) if kind == "add")
    for number in reversed(range(len(additions))):
        for form in forms(additions[number][2]):
            waiting[form].append(number)
    unused = set(range(len(additions)))

    def take_added(line, start):
        for form in forms(line):
            rows = waiting[form]
            while rows and rows[-1] not in unused:
                rows.pop()
            for number in reversed(rows):
                if number in unused:
                    allows, k, _ = additions[number]
                    if allows(k, line, start, _change_key):
                        unused.remove(number)
                        return True
        return False

    i = j = 0
    start = None  # The row of the file where this run of changes begins.
    while i < len(old) or j < len(new):
        if i < len(old) and j < len(new) and old[i] == new[j]:
            i += 1
            j += 1
            start = None
            continue
        start = i if start is None else start
        if j < len(new) and take_added(new[j], start):
            j += 1
        elif i < len(old) and deletions[old[i]] > 0:
            deletions[old[i]] -= 1
            i += 1
        else:
            return False
    # A partial edit is not a repair. Only an identical deletion and
    # re-addition can have matched as a surviving line in the loop above.
    if any(deletions.values()):
        present = Counter(old)
        for number, (_, _, line) in enumerate(additions):
            if number in unused and deletions[line] and present[line]:
                present[line] -= 1
                deletions[line] -= 1
                unused.remove(number)
    return not unused and not any(deletions.values())


def output_collapsed(original: str | None, updated: str | None, patch: str | None) -> bool:
    """True when model output is empty or drastically shorter than the file.

    A diff that deletes the file (`+++ /dev/null`) may remove every line.
    Otherwise an empty rewrite is refused, as is one that keeps less than
    half of the non-whitespace text the diff itself would leave behind.
    """
    if patch and is_deletion_patch(patch, original):
        return False
    original = original or ""
    updated = "" if updated is None else updated
    old_body = re.sub(r"\s+", "", original)
    if not old_body:
        return False
    if not updated.strip():
        return True
    new_body = re.sub(r"\s+", "", updated)
    spec = _change_spec(patch) if patch else None
    expected = len(old_body)
    if spec and spec is not _AMBIGUOUS:
        dels, adds, _contexts = spec
        removed = sum(len(re.sub(r"\s+", "", line)) for line in dels)
        added = sum(len(re.sub(r"\s+", "", line)) for line in adds)
        expected = len(old_body) - removed + added
    if expected <= 0:
        return False
    return len(new_body) * 2 < expected


