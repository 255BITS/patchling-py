"""Conservative, source-relative decisions for anchored matching and recovery.

All ranges in a section refer to its *input*. A later hunk never searches text
inserted by an earlier one. Only a complete section can feed the next section.
"""

from __future__ import annotations

import hashlib
import re
from bisect import bisect_left
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any, TypedDict

from ._errors import PatchError, UnsafePathError
from .applydiff import (
    _AMBIGUOUS,
    _END_OF_FILE,
    _HUNK_HEADER_RE,
    _has_hunk,
    _Hunk,
    _apply_unified,
    _check_file_operation,
    _check_hunkless,
    _content_lines,
    _file_operation,
    _indexed,
    _Labels,
    _parse_groups,
    _parse_hunks_detailed,
    _ProjectFiles,
    _reads_cr,
    _replay_hunks,
    _Rows,
    changed_rows,
    check_arguments,
    check_contents,
    check_header_target,
    is_git_directory,
    narrow_sites,
    rarest_row,
    repeated,
    without_blank_end,
)
from .editblocks import BLANK, header_pair, is_parsed_edit_block, read_edit_blocks, replay_edit_blocks


def digest(text: str | None) -> str | None:
    return None if text is None else hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def check_path(path):
    if (re.match(r"[A-Za-z]:", path) or "\\" in path or is_git_directory(path)
            or any(part in ("", ".", "..") for part in path.split("/"))
            or any(c != "\t" and (ord(c) < 32 or ord(c) == 127) for c in path)):
        raise UnsafePathError("Unsafe patch path", path)


# Deliberately limited to short standalone prose. Exclude directives, code
# punctuation and sources where a whole line could be part of another token.
_PROSE = re.compile(r"[ \t]*// [A-Za-z][A-Za-z0-9 .,!?'-]{0,199}")
_DIRECTIVE = re.compile(
    r"// (?:go|build|pragma|region|endregion|fmt|lint|nolint|eslint|prettier|"
    r"nolintnextline|noinspection|nosonar|cspell|swiftlint|biome|deno|clang|rustfmt|sourceMappingURL|sourceURL|ts|noqa|istanbul|coverage|c8|fallthrough)\b", re.I
)
_MULTILINE = re.compile(r'\x60|/\*|\*/|"""|' + "'''|" + r'\\[ \t]*(?=[\r\n]|\Z)|<<|R"|@"')
_MARKER = r"\ No newline at end of file"


def _comment(line):
    if not _PROSE.fullmatch(line) or _DIRECTIVE.search(line):
        return False
    body = line.strip(BLANK)[3:]
    return (body.endswith((".", "!", "?")) or (" " in body and " - " not in body))


def _plain_source(source):
    if _MULTILINE.search(source):
        return False
    # Refuse multiline quoted strings even in languages that don't need
    # backticks, escapes or a special opening delimiter.
    for line in _content_lines(source, False):
        if line.lstrip(BLANK).startswith("//"):
            continue
        if line.count('"') % 2 or line.count("'") % 2:
            return False
    return True


def _side(ops, excluded):
    return [op for op in ops if op[0] != excluded]


def _ranges(header):
    parsed = _HUNK_HEADER_RE.match(header)
    if (not parsed or not parsed[0].isascii() or parsed[1] is None or parsed[3] is None
            or any(len(n or "") > 32 for n in parsed.groups())):
        return None
    ranges = [[int(parsed[i]), int(parsed[i + 1] or 1)] for i in (1, 3)]
    if any(start == 0 and count > 0 or max(start, count) > 2**53 - 1 for start, count in ranges):
        return None
    return ranges


def _valid_body(body, ops):
    if not ops or all(kind == "context" for kind, _, _ in ops):
        return False
    end = next((i for i, row in enumerate(body) if row.rstrip(BLANK) == _END_OF_FILE), len(body))
    if any(body[end + 1:]):
        return False  # The marker ends its hunk.
    body = body[:end]
    filled = 0
    for i, row in enumerate(body):
        if row == _MARKER:
            if not i or body[i - 1] == _MARKER:
                return False
        elif not row:
            # Editors strip the space from a blank context row, but not at the end.
            filled = max(filled, i)
            while filled < len(body) and not body[filled]:
                filled += 1
            if filled == len(body) or body[filled][0] not in " +-" or header_pair(body, filled):
                return False
        elif row[0] not in " +-":
            return False
    # A marker may end the old side, the new side, or both.
    return all(not any(op[2] for op in _side(ops, skip)[:-1]) for skip in ("add", "del"))


@dataclass
class Decision:
    """A replayable hunk and its safe-to-serialize public evidence."""

    raw: str
    ops: list
    record: dict
    start: int | None = None
    end: int | None = None
    mismatch_rows: dict = field(default_factory=dict, repr=False)
    label: str | None = None
    at_end: bool = False

    @property
    def ready(self):
        return self.record["status"] in ("matched", "satisfied")

    def refuse(self, reason, *, blocked=False):
        self.record.update(status="blocked" if blocked else "pending", reason=reason, method=None)
        if blocked:
            self.record.pop("source", None)

    def accept(self, method, start, ops):
        self.start = start
        self.ops = ops
        old, new = len(_side(ops, "add")), len(_side(ops, "del"))
        satisfied = method == "postimage"
        self.end = start + (new if satisfied else old)
        self.record.update(status="satisfied" if satisfied else "matched", method=method,
                           source=[start + 1, self.end - start], counts=[old, new])

    def mismatch(self, row, kind, expected, actual):
        offset = 0
        while offset < min(len(expected), len(actual)) and expected[offset] == actual[offset]:
            offset += 1
        tail = 0
        while (tail < min(len(expected), len(actual)) - offset
               and expected[-1 - tail] == actual[-1 - tail]):
            tail += 1
        if len(expected) == len(actual):
            # In pixel data and other fixed-width records there may be many
            # distinct edits on a line. Point at the first differing run.
            end = offset
            while end < len(expected) and expected[end] != actual[end]:
                end += 1
            tail = len(expected) - end
        self.refuse("deletion_mismatch" if kind == "del" else "context_mismatch")
        self.record.update(source_line=row + 1, column=offset + 1,
                           expected_length=len(expected) - offset - tail,
                           actual_length=len(actual) - offset - tail,
                           expected_sha256=digest(expected), actual_sha256=digest(actual))
        # Keep references separate from the safe record. Redact the complete
        # row before cropping so neither edge can reveal a partial credential.
        self.mismatch_rows = {"expected_excerpt": expected, "actual_excerpt": actual}


def _unanchored(d, empty):
    """Without old rows only an empty file or its end can locate an insertion."""
    ranges = d.record["ranges"]
    return (not _side(d.ops, "add") and not (d.label is not None and d.at_end)
            and not (empty and (d.label is not None or ranges and not ranges[0][0])))


def _read(patch, path, section, original=None):
    rows = _content_lines(patch, _reads_cr(patch, original))
    headers = [i for i, row in enumerate(rows) if row.startswith("@@")]
    if not headers:
        if not _has_hunk(patch) and patch.startswith("diff --git ") and not _file_operation(patch):
            return  # A mode change leaves the text alone.
        headers = [0]
    parsed = _parse_hunks_detailed(patch, True, original=original)
    valid = parsed is not None and parsed is not _AMBIGUOUS and len(parsed) == len(headers)
    for i, (begin, end) in enumerate(zip(headers, headers[1:] + [len(rows)], strict=True)):
        raw = "\n".join(rows[begin:end])
        header = rows[begin] if rows else ""
        ranges = _ranges(header)
        record = dict(path=path, section=section, hunk=i + 1, sha256=digest(raw), stage="local",
                      ranges=ranges, candidates=[], method=None, status="pending", reason=None)
        hunk = parsed[i] if valid else _Hunk(0, [])
        ops = hunk.ops
        if ops:
            record["counts"] = [len(_side(ops, excluded)) for excluded in ("add", "del")]
        decision = Decision(raw, ops, record, label=hunk.label, at_end=hunk.at_end)
        if (not (ranges or hunk.label is not None) or not _valid_body(rows[begin + 1:end], ops)
                or "\x00" in raw):
            decision.refuse("malformed_hunk")
        yield decision


@dataclass
class Section:
    original: str
    patch: str
    decisions: list[Decision]
    literal: bool
    bom: str = ""

    @property
    def complete(self):
        return all(d.ready for d in self.decisions)

    @property
    def unsafe(self):
        """The first reason that rules out a less strict matcher, or None. A malformed hunk comes first."""
        reasons = [d.record["reason"] for d in self.decisions
                   if d.record["reason"] in {"ambiguous_match", "overlapping_hunk", "malformed_hunk",
                                             "unverified_gap", "newline_mismatch", "label_mismatch"}
                   or d.record["reason"] == "no_anchor" and not _side(d.ops, "add")]
        return "malformed_hunk" if "malformed_hunk" in reasons else next(iter(reasons), None)

    def adds_below_end(self):
        """Whether an insertion follows a row that an earlier hunk marks as the end of the file."""
        ended = False
        for d in self.decisions:
            if ended and not _side(d.ops, "add"):
                return True
            ended = ended or d.record["status"] == "matched" and any(op[2] for op in _side(d.ops, "del"))
        return False

    def matched(self, method):
        for d in self.decisions:
            if not d.ready or method == "deleted":
                d.record.update(status="matched", method=method, reason=None)
                if d.start is not None:
                    d.record["source"] = [d.start + 1, d.end - d.start]
        self.rebase()

    def repaired(self, status, reason=None):
        complete = self.complete
        for d in self.decisions:
            if not d.ready or complete:
                d.record["repair"] = dict(status=status, reason=reason)

    def can_retry_context(self):
        """Only try existing CLI strategies if no deletion or ordering conflict exists."""
        lines = _content_lines(self.original, self.literal)
        for d in self.decisions:
            if d.ready:
                continue
            reason = d.record["reason"]
            if reason not in ("context_mismatch", "unverified_gap") or d.start is None:
                return False
            old = _side(d.ops, "add")
            mismatches = [i for i, (_, text, _) in enumerate(old) if lines[d.start + i] != text]
            if any(old[i][0] == "del" for i in mismatches):
                return False
            # The outer row may occur elsewhere in a file. The pre-existing
            # edge matcher can independently prove a *contiguous* span.
            if reason == "unverified_gap" and mismatches not in ([0], [len(old) - 1]):
                return False
        return True

    def rebase(self):
        """Map coordinates into the private stage, counting only confirmed edits."""
        shift = 0
        for d in self.decisions:
            if d.start is not None and d.record["status"] != "blocked":
                old = d.end - d.start
                new = d.record["counts"][1] if d.ready else old
                d.record["staged"] = [d.start + 1 + shift, new]
                shift += new - old

    def replay(self):
        """Return the private staged text, omitting pending and already satisfied edits."""
        self.rebase()
        parsed = [_Hunk(d.start, d.ops, len(_side(d.ops, "del"))) for d in self.decisions
                  if d.record["status"] == "matched"]
        result = _replay_hunks(self.original, parsed, self.literal)
        if result is None:
            raise PatchError("Staged hunk no longer matches its source")
        return self.bom + result


class _Source(_Labels):
    def __init__(self, source, literal, exact=False):
        self.rows = _Rows(_content_lines(source, literal))
        super().__init__(self.rows.rows)
        self.unterminated = bool(source) and not source.endswith("\n" if literal else ("\n", "\r"))
        self.positions = self.rows.positions
        self.source = None if literal or exact else source

    @cached_property
    def comments(self):
        return self.source is not None and _plain_source(self.source)

    def spans(self, ops, *, gaps=False, limit=2):
        """Find witnesses, two unless told otherwise. Never use a line number to break a tie."""
        old = _side(ops, "add")
        if not old:
            return []
        hits = []
        allow_gap = (gaps and len(old) >= 4
                     and ops[0][0] == ops[-1][0] == "context"
                     and any(k == "del" for k, _, _ in ops))
        # A gap starts at the third row or later, so either row above it fixes the start.
        offset, seeds = rarest_row(self.positions, [text for _, text, _ in (old[:2] if allow_gap else old)])
        for seed in seeds:
            start = seed - offset
            if start < 0:
                continue
            if start + len(old) > len(self.lines):
                break
            pos = start
            gap = []
            for i, (kind, text, marker) in enumerate(ops):
                if kind == "add":
                    continue
                if (allow_gap and not gap and i and ops[i - 1][0] == "context"
                        and pos >= start + 2 and start + len(old) - pos >= 2
                        and pos < len(self.lines) and self.lines[pos] != text and self.comments):
                    while (pos < len(self.lines) and self.lines[pos] != text
                           and len(gap) < 3 and _comment(self.lines[pos])):
                        gap.append(("context", self.lines[pos], False))
                        pos += 1
                    if gap:
                        insert = i
                if (pos >= len(self.lines) or self.lines[pos] != text
                        or marker and not (self.unterminated and pos + 1 == len(self.lines))):
                    break
                pos += 1
            else:
                if (any(nl and k != "del" for k, _, nl in ops) and pos != len(self.lines)):
                    continue
                if gap:
                    # Require meaningful exact anchors on both sides of the gap.
                    if not all(any(k != "add" and re.search("[A-Za-z0-9]", text)
                                   for k, text, _ in side) for side in (ops[:insert], ops[insert:])):
                        continue
                    hits.append((start, ops[:insert] + gap + ops[insert:]))
                else:
                    hits.append((start, ops))
                if len(hits) == limit:
                    break
        return hits

    def narrow(self, d, hits, post, new_count, cursor):
        """Without a line number, only sites after the cursor compete. A label can choose one."""
        spans = [(i, i + len(_side(ops, "add")), ops, False) for i, ops in hits]
        spans += [(i, i + new_count, d.ops, True) for i, _ in post]
        sites = [(i, end, *changed_rows(ops, i, end, finished)) for i, end, ops, finished in spans]
        ahead = [site for site in sites if site[0] >= cursor] or sites
        kept = set(narrow_sites(self, ahead, d.label, d.at_end, lambda site: site[2:]))
        return ([hit for hit, site in zip(hits, sites) if site in kept][:2],
                [hit for hit, site in zip(post, sites[len(hits):]) if site in kept][:2])

    def disputed(self, d, old, start, cursor):
        """Another copy of the old rows, if an end-of-file marker selected one that the line number does not name.

        A marker on the last old row is verified. So it gives way only to the copy that the number names.
        """
        named = d.record["ranges"][0][0] - 1 if d.record["ranges"] else start
        if not old or named == start or not any(marker for _, _, marker in d.ops):
            return []
        others = (at for at in self.rows.blocks([text for _, text, _ in old], cursor) if at != start)
        return next(([[at + 1, len(old)]] for at in others if at == named or not old[-1][2]), [])

    def has_gap(self, old):
        """Refuse a loose subsequence before a changed-lines-only fallback.

        If every old row is present in order but only by skipping source
        lines, the narrow comment check must have approved those lines.
        This search can only veto a match. It cannot authorize an edit.
        """
        cursor = 0
        gap = False
        for i, (_, text, _) in enumerate(old):
            positions = self.positions.get(text, ())
            index = bisect_left(positions, cursor)
            if index == len(positions):
                return False
            if i and positions[index] > cursor:
                gap = True
            cursor = positions[index] + 1
        return gap

    def explain(self, d, old):
        # Vote only to locate a *diagnostic*, never to authorize a write.
        scores = Counter()
        for offset, (_, text, _) in enumerate(old):
            positions = self.positions.get(text, ())
            if len(positions) <= 32 and text.strip(BLANK):
                scores.update(i - offset for i in positions if 0 <= i - offset <= len(self.lines) - len(old))
        best = max(scores.values(), default=0)
        starts = sorted(i for i, score in scores.items() if score == best)
        d.record["candidates"] = [[i + 1, len(old)] for i in starts[:4]]
        if len(starts) != 1:
            d.refuse("ambiguous_match" if starts else "no_anchor")
            return
        d.start = starts[0]
        d.end = d.start + len(old)
        for i, (kind, text, _) in enumerate(old, d.start):
            if self.lines[i] != text:
                d.mismatch(i, kind, text, self.lines[i])
                return
        d.refuse("newline_mismatch")

    def locate(self, d, cursor=0, portable=False):
        old, new = _side(d.ops, "add"), _side(d.ops, "del")
        bare = d.label is not None
        if not old:
            if not _unanchored(d, not self.lines):
                d.accept("exact", len(self.lines), d.ops)
                d.record["candidates"] = [d.record["source"]]
            else:
                d.refuse("no_anchor")
            return
        hits, post, mislabelled = self.sites(d, cursor)
        if mislabelled:
            d.refuse("label_mismatch")
            return
        cut = None if hits or post else without_blank_end(self.rows, d.ops)
        if cut and narrow_sites(self, [(cut[0], len(self.lines))], d.label, d.at_end,
                                lambda site: changed_rows(cut[1], *site)):
            hits = [cut]
        else:
            cut = None
        d.record["candidates"] = [[i + 1, len(_side(ops, "add"))] for i, ops in hits]
        d.record["candidates"].extend([i + 1, len(new)] for i, _ in post)
        if len(hits) == 1 and not post:
            d.record["candidates"].extend(repeated(self.rows, cut[1] if cut else d.ops, hits[0][0]))
        if not portable and len(d.record["candidates"]) == 1:
            d.record["candidates"].extend(self.disputed(d, old, (hits or post)[0][0], cursor))
        if len(d.record["candidates"]) > 1:
            d.refuse("ambiguous_match")
        elif post:
            d.accept("postimage", post[0][0], d.ops)
        elif hits:
            start, aligned = hits[0]
            d.accept("trailing_blank" if cut else "comment_gap" if aligned is not d.ops else "exact", start, aligned)
        else:
            self.diagnose(d, old)

    def diagnose(self, d, old):
        """Say why the old rows of a hunk are nowhere in the file."""
        self.explain(d, old)
        if d.record["reason"] != "newline_mismatch" and self.has_gap(old):
            d.refuse("unverified_gap")

    def sites(self, d, cursor):
        """The places that hold the old rows of a hunk, and those that hold its whole result.

        Without a line number its label and End of File flag narrow them. Also tell whether none is left.
        """
        old, new = _side(d.ops, "add"), _side(d.ops, "del")
        bare = d.label is not None
        limit = None if bare else 2
        hits = self.spans(d.ops, gaps=True, limit=limit)
        # A lone '+' anywhere in the file is no evidence. Require the entire
        # output with retained, nonblank context on both sides of the edits.
        post = []
        if (d.ops[0][0] == d.ops[-1][0] == "context"
                and d.ops[0][1].strip(BLANK) and d.ops[-1][1].strip(BLANK)
                and (any(k == "add" and text.strip(BLANK) for k, text, _ in new)
                     or all(k != "add" for k, _, _ in d.ops))
                and [o[1:] for o in old] != [o[1:] for o in new]):
            post = self.spans([("context", text, marker) for _, text, marker in new], limit=limit)
        if bare and (hits or post):
            hits, post = self.narrow(d, hits, post, len(new), cursor)
            return hits, post, not hits and not post
        return hits, post, False


def plan_section(original, patch, path, section=1, *, blocked=False, portable=False):
    """Match the hunks of one section. Only the portable functions let an end-of-file
    marker select a copy if the line number names another one."""
    decisions = list(_read(patch, path, section, original))
    section_hash, source_hash = digest(patch), digest(original)
    literal = _reads_cr(patch, original)
    bom = ""
    if original.startswith("\ufeff") and not any(
            text.startswith("\ufeff") for d in decisions for _, text, _ in d.ops):
        bom, original = original[0], original[1:]
    source = _Source(original, literal, _indexed(patch))
    cursor = 0
    for d in decisions:
        d.record.update(section_sha256=section_hash, source_sha256=source_hash)
        if d.record["reason"]:
            continue
        if blocked:
            d.refuse("prior_section", blocked=True)
        else:
            counts = d.record["counts"]
            source.locate(d, cursor, portable)
            if d.start is not None:
                if d.start < cursor:
                    d.record["counts"] = counts
                    d.refuse("overlapping_hunk", blocked=True)
                cursor = max(cursor, d.end)
    plan = Section(original, patch, decisions, literal, bom)
    plan.rebase()
    return plan


def match_edit_block(path, original, patch):
    """The existing edit-block grammar is one atomic operation per path."""
    try:
        output = replay_edit_blocks(original, read_edit_blocks(patch, single_file=True) or [])
    except PatchError:
        output = None
    sha = digest(patch)
    record = {
        "path": path, "stage": "local", "section": 1, "hunk": 1, "ranges": None, "candidates": [],
        "sha256": sha, "section_sha256": sha, "source_sha256": digest(original),
        "method": "edit_block", "status": "matched", "reason": None,
    }
    decision = Decision(patch, [], record)
    if output is None:
        decision.refuse("search_mismatch")
    return decision, output


def reason_code(reason):
    """The PatchError code for a hunk's reason."""
    return {"ambiguous_match": "ambiguous", "malformed_hunk": "invalid_patch"}.get(reason, "no_match")


def check_sections(groups, files, *, updates=False):
    """Recount updates and pure additions. Never reinterpret indexed edits or deletes.

    Recovery records a malformed update instead. Pass `updates` to refuse it.
    """
    for path, sections in groups:
        for patch in sections:
            if is_parsed_edit_block(patch):
                continue
            operation = _file_operation(patch)
            if not _has_hunk(patch):
                try:
                    _check_hunkless(patch, operation, anchored=True)
                except PatchError as exc:
                    raise PatchError(str(exc), exc.code, path) from None
                continue
            indexed = _indexed(patch)
            if not operation and not indexed and not updates:
                continue
            for d in _read(patch, path, 1, files.get(path)):
                if updates and not operation and d.record["reason"]:
                    raise PatchError("Invalid hunk", path=path, reason="malformed_hunk")
                if not operation and not indexed:
                    continue
                counts = d.record.get("counts")
                ranges = d.record["ranges"]
                if (d.record["reason"]
                        or ranges and ranges[0][1] != counts[0]
                        or ranges and (indexed or operation != "create") and ranges[1][1] != counts[1]
                        or operation == "create" and counts[0]
                        or operation == "delete" and counts[1]):
                    raise PatchError("Invalid literal file operation", path=path)


def check_targets(groups, files):
    """The anchored checks of the file names."""
    for path, sections in groups:
        check_path(path)
        check_header_target(path, sections, files)


def check_groups(groups, files):
    """The anchored checks that need no matching."""
    for group in groups:
        check_targets([group], files)
        check_sections([group], files)


class _HunkEvidence(TypedDict, total=False):
    counts: list[int]
    source: list[int]
    staged: list[int]
    source_line: int
    column: int
    expected_length: int
    actual_length: int
    expected_sha256: str
    actual_sha256: str
    repair: dict[str, Any]


class HunkDecision(_HunkEvidence):
    """Evidence for one hunk, without source text. Ranges are [one-based start, row count]."""

    path: str
    section: int
    hunk: int
    stage: str
    status: str
    method: str | None
    reason: str | None
    ranges: list[list[int]] | None
    candidates: list[list[int]]
    sha256: str
    section_sha256: str
    source_sha256: str | None


@dataclass(repr=False)
class AnchoredPlan:
    """Offline preview. Only `files` contains complete file updates."""

    files: dict[str, str]
    staged: dict[str, str]
    hunks: list[HunkDecision]

    @property
    def pending(self) -> list[str]:
        """Paths still waiting for review, in first appearance order."""
        return list(self.staged)


def plan_anchored(diff_text: str, files: Mapping[str, str]) -> AnchoredPlan:
    """Preview a proposal without exposing a partial edit as a completed file.

    Keep the source and staged maps private. The hunk records omit their text.
    Malformed proposals and file operation conflicts raise PatchError for the
    whole plan.
    """
    check_arguments("plan_anchored", diff_text, files)
    return _plan(diff_text, files)


def _plan(diff_text, files, *, complete=False):
    preview = AnchoredPlan(dict(files), {}, [])
    groups = _parse_groups(diff_text, True, files)
    if diff_text.removeprefix("\ufeff").strip(BLANK) and not groups:
        raise PatchError("Expected a patch")
    check_contents(groups, files)
    check_sections(groups, files, updates=True)
    for path, sections in groups:
        check_path(path)
        check_header_target(path, sections, files)
        try:
            pending = _plan_file(preview, path, sections)
        except PatchError as exc:
            raise PatchError(str(exc), exc.code, path) from exc
        if not pending:
            continue
        if complete:
            row = next(d for d in preview.hunks if d["reason"])
            raise PatchError(f"{path} section {row['section']} hunk {row['hunk']}: {row['reason']}",
                             reason_code(row["reason"]), path, row["reason"], row["section"], row["hunk"])
        preview.staged[path] = preview.files.pop(path)
        if path in files:
            preview.files[path] = files[path]
    return preview


def _plan_file(preview, path, sections):
    """Replay one file's sections. Return whether some hunks are still pending."""
    result = preview.files
    blocked = False
    for i, patch in enumerate(sections, 1):
        original = result.get(path)
        if blocked and _file_operation(patch):
            continue
        if is_parsed_edit_block(patch):
            result[path] = replay_edit_blocks(original, read_edit_blocks(patch, single_file=True) or [])
            continue
        if original is not None and not _has_hunk(patch) and not patch.startswith("diff --git "):
            if not _file_operation(patch):
                raise PatchError("Expected @@ after the file header")
        operation = _check_file_operation(original, patch, anchored=True)
        if operation is not None:
            if operation[0] == "deleted":
                result.pop(path, None)
            continue
        if _file_operation(patch) == "create":
            updated = _apply_unified("", patch, exact_positions=True)
            if updated is None:
                raise PatchError("Invalid creation")
            result[path] = updated
            continue
        if original is None:
            raise PatchError("Missing file", "missing_file")
        section = plan_section(original, patch, path, i, blocked=blocked, portable=True)
        if any(_unanchored(d, not section.original) for d in section.decisions):
            raise PatchError("An insertion needs context")
        if section.adds_below_end():
            raise PatchError("Content after the end-of-file marker")
        preview.hunks.extend(d.record for d in section.decisions)
        if not blocked:
            result[path] = section.replay()
            blocked = not section.complete
    return blocked


def _project_plan(project_dir, diff_text):
    """The files a patch names and their plan, or an empty plan for a refused patch."""
    try:
        project = _ProjectFiles(project_dir)
        files = {path: project.get(path) for path, _ in _parse_groups(diff_text, True, project)}
        files = {path: text for path, text in files.items() if text is not None}
        return files, _plan(diff_text, files)
    except ValueError:
        return {}, AnchoredPlan({}, {}, [])


def already_applied(project_dir, diff_text):
    """Whether every hunk's result is already in the project, so that nothing is left to change."""
    files, plan = _project_plan(project_dir, diff_text)
    return plan.files == files and bool(plan.hunks) and all(d["status"] == "satisfied" for d in plan.hunks)


def is_ambiguous(project_dir, diff_text):
    """Whether a hunk fits several places, or its result may already be there."""
    return any(d["reason"] == "ambiguous_match" for d in _project_plan(project_dir, diff_text)[1].hunks)


def apply_anchored(diff_text: str, files: Mapping[str, str]) -> dict[str, str]:
    """Apply an ordered, unambiguous patch offline. Raise PatchError on refusal.

    Input files stay untouched. This opt-in matcher never adapts identifiers
    or uses a provider. Explicit creates and deletes retain their normal guards.
    """
    check_arguments("apply_anchored", diff_text, files)
    return _plan(diff_text, files, complete=True).files
