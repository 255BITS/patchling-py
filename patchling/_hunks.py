"""Conservative, source-relative decisions for anchored matching and recovery.

All ranges in a section refer to its *input*. A later hunk never searches text
inserted by an earlier one. Only a complete section can feed the next section.
"""

from __future__ import annotations

import hashlib
import re
from bisect import bisect_left
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from .applydiff import (
    _AMBIGUOUS,
    _GIT_INDEX,
    _HUNK_HEADER_RE,
    PatchError,
    _apply_unified,
    _check_file_operation,
    _content_lines,
    _file_operation,
    _literal_cr,
    _parse_hunks_detailed,
    _patch_groups,
    _replay_hunks,
)
from .editblocks import apply_edit_blocks, is_parsed_edit_block, read_edit_blocks


def digest(text: str | None) -> str | None:
    return None if text is None else hashlib.sha256(text.encode("utf-8")).hexdigest()


def safe_path(path):
    return (not re.match(r"^[A-Za-z]:", path) and "\\" not in path
            and all(p not in ("", ".", "..") for p in path.split("/"))
            and not any(ord(c) < 32 or ord(c) == 127 for c in path))


# Deliberately limited to short standalone prose. Exclude directives, code
# punctuation and sources where a whole line could be part of another token.
_PROSE = re.compile(r"[ \t]*// [A-Za-z][A-Za-z0-9 .,!?'-]{0,199}")
_DIRECTIVE = re.compile(
    r"// (?:go|build|pragma|region|endregion|fmt|lint|nolint|eslint|prettier|"
    r"nolintnextline|noinspection|nosonar|cspell|swiftlint|biome|deno|clang|rustfmt|sourceMappingURL|sourceURL|ts|noqa|istanbul|coverage|c8|fallthrough)\b", re.I
)
_MULTILINE = re.compile(r'\x60|/\*|\*/|"""|' + "'''|" + r'\\[ \t]*\r?$|<<|R"|@"', re.M)
_MARKER = r"\ No newline at end of file"


def _comment(line):
    if not _PROSE.fullmatch(line) or _DIRECTIVE.search(line):
        return False
    body = line.lstrip()[3:].rstrip()
    return (body.endswith((".", "!", "?")) or (" " in body and " - " not in body))


def _plain_source(source):
    if _MULTILINE.search(source):
        return False
    # Refuse multiline quoted strings even in languages that don't need
    # backticks, escapes or a special opening delimiter.
    for line in _content_lines(source, False):
        if line.lstrip().startswith("//"):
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
    for i, row in enumerate(body):
        if row == _MARKER:
            if not i or body[i - 1] == _MARKER:
                return False
        elif not row or row[0] not in " +-":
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

    def mismatch(self, row, reason, expected, actual):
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
        self.refuse(reason)
        self.record.update(source_line=row + 1, column=offset + 1,
                           expected_length=len(expected) - offset - tail,
                           actual_length=len(actual) - offset - tail,
                           expected_sha256=digest(expected), actual_sha256=digest(actual))
        # Keep references separate from the safe record. Redact the complete
        # row before cropping so neither edge can reveal a partial credential.
        self.mismatch_rows = {"expected_excerpt": expected, "actual_excerpt": actual}


def _read(patch, path, section):
    rows = _content_lines(patch, _literal_cr(patch))
    headers = [i for i, row in enumerate(rows) if row.startswith("@@")]
    if not headers:
        headers = [0]
    parsed = _parse_hunks_detailed(patch, True)
    valid = parsed is not None and parsed is not _AMBIGUOUS and len(parsed) == len(headers)
    for i, (begin, end) in enumerate(zip(headers, headers[1:] + [len(rows)], strict=True)):
        raw = "\n".join(rows[begin:end])
        header = rows[begin] if rows else ""
        ranges = _ranges(header)
        record = dict(path=path, section=section, hunk=i + 1, sha256=digest(raw), stage="local",
                      ranges=ranges, candidates=[], method=None, status="pending", reason=None)
        ops = parsed[i][1] if valid else []
        if ops:
            record["counts"] = [len(_side(ops, excluded)) for excluded in ("add", "del")]
        decision = Decision(raw, ops, record)
        if (not (ranges or header == "@@") or not _valid_body(rows[begin + 1:end], ops)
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
        return any(d.record["reason"] in {"ambiguous_match", "overlapping_hunk", "malformed_hunk",
                                          "unverified_gap", "newline_mismatch"}
                   or d.record["reason"] == "no_anchor" and not _side(d.ops, "add")
                   for d in self.decisions)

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
        parsed = [(d.start, d.ops, len(_side(d.ops, "del"))) for d in self.decisions
                  if d.record["status"] == "matched"]
        result = _replay_hunks(self.original, parsed, self.literal, exact_positions=True)
        if result is None:
            raise PatchError("Staged hunk no longer matches its source")
        return self.bom + result


class _Source:
    def __init__(self, source, literal):
        self.lines = _content_lines(source, literal)
        self.unterminated = bool(source) and not source.endswith("\n" if literal else ("\n", "\r"))
        self.positions = defaultdict(list)
        for i, text in enumerate(self.lines):
            self.positions[text].append(i)
        self.comments = not literal and _plain_source(source)

    def spans(self, ops, *, gaps=False):
        """Find at most two witnesses. Never use a line number to break a tie."""
        old = _side(ops, "add")
        if not old:
            return []
        hits = []
        allow_gap = (gaps and self.comments and len(old) >= 4
                     and ops[0][0] == ops[-1][0] == "context"
                     and any(k == "del" for k, _, _ in ops))
        for start in self.positions.get(old[0][1], ()):
            pos = start
            gap = []
            for i, (kind, text, marker) in enumerate(ops):
                if kind == "add":
                    continue
                if (allow_gap and not gap and i and ops[i - 1][0] == "context"
                        and pos >= start + 2 and start + len(old) - pos >= 2):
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
                if len(hits) == 2:
                    break
        return hits

    def gap_positions(self, old):
        """Earliest ordered alignment. Skips can veto a match, never prove it."""
        cursor = 0
        aligned = []
        for _, text, _ in old:
            positions = self.positions.get(text, ())
            index = bisect_left(positions, cursor)
            if index == len(positions):
                return None
            aligned.append(positions[index])
            cursor = positions[index] + 1
        return aligned if aligned[-1] - aligned[0] + 1 > len(old) else None

    def explain_gap(self, d, old, aligned):
        # Every possible alignment lies between the earliest and latest
        # subsequences. Never single out a row when those witnesses differ.
        cursor = len(self.lines)
        for i in reversed(range(len(old))):
            positions = self.positions[old[i][1]]
            cursor = positions[bisect_left(positions, cursor) - 1]
            if cursor != aligned[i]:
                d.refuse("unverified_gap")
                d.record["gap_ambiguous"] = True
                return
        gaps = []
        index = 0
        for row, (kind, _, _) in enumerate(d.ops, 1):
            if kind == "add":
                continue
            if index and (length := aligned[index] - aligned[index - 1] - 1):
                gaps.append(dict(source=[aligned[index - 1] + 2, length], patch_row=row))
            index += 1
        first = gaps[0]["source"][0] - 1
        d.mismatch(first, "unverified_gap", "", self.lines[first])
        d.record["gaps"] = gaps

    def explain(self, d, old, aligned):
        # Vote only to locate a *diagnostic*, never to authorize a write.
        scores = Counter()
        for offset, (_, text, _) in enumerate(old):
            positions = self.positions.get(text, ())
            if len(positions) <= 32 and text.strip():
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
                if not aligned:
                    reason = "deletion_mismatch" if kind == "del" else "context_mismatch"
                    d.mismatch(i, reason, text, self.lines[i])
                return
        d.refuse("newline_mismatch")

    def locate(self, d):
        old, new = _side(d.ops, "add"), _side(d.ops, "del")
        if not old:
            d.refuse("no_anchor")
            return
        hits = self.spans(d.ops, gaps=True)
        # A lone '+' anywhere in the file is no evidence. Require the entire
        # output with retained, nonblank context on both sides of the edits.
        post = []
        if (d.ops[0][0] == d.ops[-1][0] == "context"
                and d.ops[0][1].strip() and d.ops[-1][1].strip()
                and (any(k == "add" and text.strip() for k, text, _ in new)
                     or all(k != "add" for k, _, _ in d.ops))
                and [o[1:] for o in old] != [o[1:] for o in new]):
            post = self.spans([("context", text, marker) for _, text, marker in new])
        d.record["candidates"] = [[i + 1, len(_side(ops, "add"))] for i, ops in hits]
        d.record["candidates"].extend([i + 1, len(new)] for i, _ in post)
        if len(hits) + len(post) > 1:
            d.refuse("ambiguous_match")
        elif post:
            d.accept("postimage", post[0][0], d.ops)
        elif hits:
            start, aligned = hits[0]
            d.accept("comment_gap" if aligned is not d.ops else "exact", start, aligned)
        else:
            aligned = self.gap_positions(old)
            self.explain(d, old, aligned)
            if aligned and d.record["reason"] != "newline_mismatch":
                self.explain_gap(d, old, aligned)


def plan_section(original, patch, path, section=1, *, blocked=False):
    decisions = list(_read(patch, path, section))
    section_hash, source_hash = digest(patch), digest(original)
    literal = _literal_cr(patch)
    bom = ""
    if original.startswith("\ufeff") and not any(
            text.startswith("\ufeff") for d in decisions for _, text, _ in d.ops):
        bom, original = original[0], original[1:]
    source = _Source(original, literal)
    cursor = 0
    for d in decisions:
        d.record.update(section_sha256=section_hash, source_sha256=source_hash)
        if blocked:
            d.refuse("prior_section", blocked=True)
        elif not d.record["reason"]:
            source.locate(d)
            if d.start is not None:
                if d.start < cursor:
                    d.refuse("overlapping_hunk", blocked=True)
                cursor = max(cursor, d.end)
    plan = Section(original, patch, decisions, literal, bom)
    plan.rebase()
    return plan


def match_edit_block(path, original, patch):
    """The existing edit-block grammar is one atomic operation per path."""
    output = apply_edit_blocks(original or "", read_edit_blocks(patch, single_file=True) or [])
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


def check_sections(diff_text, groups):
    """Recount updates and pure additions. Never reinterpret indexed edits or deletes."""
    if "\x00" in diff_text:
        raise PatchError("Invalid patch")
    for path, sections in groups:
        if not safe_path(path):
            raise PatchError("Unsafe patch path")
        for patch in sections:
            if is_parsed_edit_block(patch):
                continue
            operation = _file_operation(patch)
            indexed = _GIT_INDEX.search(patch) is not None
            if not operation and not indexed:
                continue
            if not re.search("^@@", patch, re.MULTILINE):
                continue  # Existing metadata-only create and delete guards.
            for d in _read(patch, path, 1):
                counts = d.record.get("counts")
                ranges = d.record["ranges"]
                if (d.record["reason"]
                        or ranges and ranges[0][1] != counts[0]
                        or ranges and (indexed or operation != "create") and ranges[1][1] != counts[1]
                        or operation == "create" and counts[0]
                        or operation == "delete" and counts[1]):
                    raise PatchError("Invalid literal file operation")


@dataclass(repr=False)
class AnchoredPlan:
    """Offline preview. Only `files` contains complete file updates."""

    files: dict[str, str]
    staged: dict[str, str]
    hunks: list[dict]

    @property
    def pending(self) -> list[str]:
        """Paths still waiting for review, in first appearance order."""
        return list(self.staged)


def plan_anchored(diff_text: str, files: dict[str, str]) -> AnchoredPlan:
    """Preview a proposal without exposing a partial edit as a completed file.

    Keep the source and staged maps private. The hunk records omit their text.
    Malformed proposals and file operation conflicts fail the whole plan.
    """
    result = dict(files)
    preview = AnchoredPlan(result, {}, [])
    groups = _patch_groups(diff_text, anchored=True)
    if diff_text.strip() and not groups:
        raise PatchError("Invalid patch")
    for path, sections in groups:
        blocked = False
        for i, patch in enumerate(sections, 1):
            original = result.get(path)
            if blocked and _file_operation(patch):
                continue
            if is_parsed_edit_block(patch):
                _, updated = match_edit_block(path, original, patch)
                if updated is None:
                    raise PatchError("SEARCH did not identify a unique target")
                result[path] = updated
                continue
            operation = _check_file_operation(original, patch)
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
                raise PatchError("Missing file")
            section = plan_section(original, patch, path, i, blocked=blocked)
            if any(d.record["reason"] == "malformed_hunk" or not _side(d.ops, "add")
                   for d in section.decisions):
                raise PatchError("Invalid hunk")
            preview.hunks.extend(d.record for d in section.decisions)
            if not blocked:
                result[path] = section.replay()
                blocked = not section.complete
        if blocked:
            preview.staged[path] = result.pop(path)
            if path in files:
                result[path] = files[path]
    return preview


def apply_anchored(diff_text: str, files: dict[str, str]) -> dict[str, str]:
    """Apply an ordered, unambiguous patch offline. Raise ValueError on refusal.

    Input files stay untouched. This opt-in matcher never adapts identifiers
    or uses a provider. Explicit creates and deletes retain their normal guards.
    """
    plan = plan_anchored(diff_text, files)
    if plan.staged:
        row = next(d for d in plan.hunks if d["reason"])
        raise PatchError(f"{row['path']} section {row['section']} hunk {row['hunk']}: {row['reason']}")
    return plan.files
