"""
Module: applydiff

Contains the function to apply unified git diffs to files on disk.
"""

from __future__ import annotations

from pathlib import Path
import codecs
import difflib
import logging
import os
import re
import stat
from collections import Counter, defaultdict

from ._diagnostics import diagnostic_logger
from .editblocks import apply_edit_blocks, is_parsed_edit_block, read_edit_blocks

# Same separators as extractDiffBlocks in 255BITS/patchling (src/text.js).
# str.splitlines() also splits on vertical tab and unicode separators, which
# would diverge from that reference.
_LINE_BREAK = re.compile(r"\r\n|\r|\n")
_GIT_INDEX = re.compile(r"^index [0-9a-f]+\.\.[0-9a-f]+(?: [0-7]+)?$", re.M)
_DELETE_HEADER = re.compile(r"\+{2,3}[ \t]+/dev/null(?:\t.*| *)")


def _split_lines(text):
    """Split CR, LF and CRLF only, as splitLines does in JS."""
    parts = _LINE_BREAK.split(text)
    if parts[-1] == "":
        parts.pop()
    return parts


def _literal_cr(patch):
    # LF-framed Git patches carry literal CR bytes in their body rows.
    # Even without CR in the patch, an indexed insertion can add an LF
    # between two CRLF lines. Do not inherit an adjacent CR in that case.
    return ("\r" in patch or _GIT_INDEX.search(patch) is not None) and re.search(
        r"^(?:diff --git |--- |@@)[^\r\n]*\n", patch, re.M
    ) is not None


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
    lines = text.split("\n") if _literal_cr(text) else _LINE_BREAK.split(text)
    for line in lines:
        stripped = line.strip()
        if not in_block:
            if stripped.startswith("```") and stripped[3:].strip() == "diff":
                in_block = True
                indent = line[:line.index("```")]
                current = []
            continue
        # A space-prefixed Markdown fence inside a hunk is source context.
        if line.rstrip() in ("```", indent + "```"):
            flush()
            in_block = False
            current = []
            continue
        current.append(line)

    if in_block:
        flush()
    return blocks


def _prefer_fenced_diff_blocks(diff_text):
    """Use ```diff fence bodies when present; otherwise keep the raw diff.

    Multiple fences are joined the same way the JS callLlmForDiff path joins
    extractDiffBlocks() results, with a newline between blocks. Each block
    already ends in a newline, so adjacent blocks stay separated by a blank
    line and remain valid unified diffs.
    """
    # A raw patch can contain a Markdown diff fence as ordinary hunk context.
    if re.match(r"^(?:diff --git |a/|---?\s|@@|\*\*\* Begin Patch)", diff_text.lstrip()):
        return diff_text
    blocks = extract_diff_blocks(diff_text)
    if not blocks:
        return diff_text
    return "\n".join(blocks)


class UnsafePathError(ValueError):
    """Raised when a diff/file path would resolve outside the project root."""


def resolve_within(root: str | Path, rel_path: str | Path) -> Path:
    """Join ``rel_path`` onto ``root`` and guarantee the result stays inside it.

    Rejects absolute paths, ``..`` escapes, and symlinks that resolve outside
    ``root``. Returns the joined (unresolved) path on success.
    """
    rel = str(rel_path)
    if not rel or "\x00" in rel:
        raise UnsafePathError(f"Refusing empty/invalid path: {rel!r}")
    candidate = Path(rel)
    if candidate.is_absolute() or rel.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", rel):
        raise UnsafePathError(f"Refusing absolute path: {rel!r}")
    root_resolved = Path(root).resolve()
    joined = Path(root) / candidate
    resolved = joined.resolve()
    if resolved != root_resolved and root_resolved not in resolved.parents:
        raise UnsafePathError(f"Refusing path outside project root: {rel!r}")
    return joined


def _single_file_sections(patch):
    if not re.match(r"^(?:diff --git |---?\s|a/|\*\*\* Begin Patch)", patch):
        return [patch]
    groups = _patch_groups(patch)
    if len(groups) > 1:
        raise PatchError("Expected a single-file patch")
    return groups[0][1] if groups else [patch]


def is_deletion_patch(patch: str) -> bool:
    return _file_operation(_single_file_sections(patch)[-1]) == "delete"


def _file_operation(patch):
    """Recognize explicit creation and deletion only in the section preamble."""
    if is_parsed_edit_block(patch):
        return None
    create = False
    for line in _split_lines(patch):
        if line.startswith("@@"):
            break
        if _DELETE_HEADER.fullmatch(line):
            return "delete"
        if re.fullmatch(r"-{2,3}[ \t]+/dev/null(?:\t.*| *)|new file mode [0-7]+", line):
            create = True
    return "create" if create else None


class PatchError(ValueError):
    """A patch has conflicting paths or would discard unrelated content."""


def _deletion_matches(original, patch, exact_positions):
    lines = _content_lines(patch, _literal_cr(patch))
    start = next((i for i, line in enumerate(lines) if line.startswith("@@")), None)
    if start is None:
        # Metadata-only Git deletes describe an empty file. Standalone
        # /dev/null headers (including Delete File directives) are explicit.
        if re.search(r"^deleted file mode ", patch, re.M):
            return original == ""
        header = next(i for i, line in enumerate(lines) if _DELETE_HEADER.fullmatch(line))
        return not any(line.strip() for line in lines[header + 1:])
    if _apply_unified(original, patch, exact_positions=exact_positions) != "":
        return False
    if not _GIT_INDEX.search(patch):
        return True
    # A real Git deletion also specifies the bytes of each terminator.
    # The general applier accepts a model's LF in place of local CRLF.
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
    return "".join(removed) == original


def _check_file_operation(original, patch, *, exact_positions=False):
    """Return a completed deletion or replay, or None to continue applying."""
    operation = _file_operation(patch)
    if operation == "delete":
        # Replaying a deletion of a missing file is harmless. If the diff
        # describes the old contents, it must account for the entire file.
        if original is not None and not _deletion_matches(original, patch, exact_positions):
            raise PatchError("Deletion does not match the complete file")
        return "deleted", None
    if operation == "create" and original:
        # Never try to resolve a creation collision with fuzzy matching or a
        # model. The only safe replay on a populated file is the same text.
        if _apply_unified("", patch, exact_positions=exact_positions) != original:
            raise PatchError("Cannot create a file over different existing content")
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
        updated = apply_patch_to_content((original or b"").decode("utf-8"), patch)
        if updated is None:
            raise ValueError(f"SEARCH did not identify a unique target in {path}")
        data = updated.encode("utf-8")
        if data != original:
            writes.append((target, data))
    if check:
        return bool(writes)
    for target, data in writes:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return bool(writes)


def apply_diff(project_dir: str | Path, diff_text: str) -> bool:
    """
    Applies a unified diff (as generated by git diff) to the files in project_dir
    using pure Python (without calling the external 'patch' command).

    Handles file modifications, new file creation, and file deletions.

    Returns:
        True if at least one file was modified (or deleted/created) as a result of the patch,
        False otherwise.
    """
    try:
        return _apply_local(project_dir, diff_text)
    except ValueError as exc:
        diagnostic_logger(logging.getLogger(__name__)).info("%s", exc)
        return False


class LocalMatchError(PatchError):
    """An ordinary unified hunk missed the local matcher and may be repairable."""


def _apply_local(project_dir, diff_text, *, check=False, matcher=None, collect_misses=False, anchored=False) -> bool:
    """Return whether this changes files. Raise on refusal, including in check mode."""
    groups = _patch_groups(diff_text, anchored=anchored)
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
                    raise LocalMatchError(f"{path}: no local smart match.")
                _, updated = match
                continue
            try:
                operation = _check_file_operation(updated, patch, exact_positions=True)
            except PatchError as exc:
                raise PatchError(f"{path}: {exc}") from exc
            if operation is not None:
                _, updated = operation
            else:
                updated = _apply_unified(updated or "", patch, exact_positions=True)
                if updated is None:
                    raise LocalMatchError(f"{path}: patch does not match the current file.")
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
    for target, updated in writes:
        if updated is None:
            target.unlink()
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(updated)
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
    for path, sections in _patch_groups(diff_text):
        if len(sections) > 1:
            # Envelope sections contain only the body. Preserve their boundaries
            # when exposing one string for callers to replay directly.
            sections = [p if re.match(r"^(?:diff --git |a/|---?\s)", p)
                        else f"--- a/{path}\n+++ b/{path}\n{p}" for p in sections]
        result.append((path, "\n".join(sections)))
    return result


def _group_sections(diffs):
    groups = defaultdict(list)
    for path, patch in diffs:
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


def _git_target(line):
    """Return the common target. A space need not delimit a Git filename."""
    if not line.startswith("diff --git ") and not (line.startswith("a/") and " b/" in line):
        return None
    names = line.removeprefix("diff --git ")
    # For supported edits Git spells the same path twice, with either
    # equal-length prefixes or none. Split in the middle so a
    # directory name containing " b/" is never mistaken for the separator.
    middle = len(names) // 2
    if len(names) % 2 and names[middle] == " ":
        pair = names[:middle], names[middle + 1:]
    else:
        pair = names.split()
    if len(pair) == 2:
        old, new = map(_git_name, pair)
        # Also handle Git's diff.mnemonicPrefix, --no-index and -R forms.
        prefixes = {"ab", "ba", "iw", "wi", "ci", "ic", "cw", "wc", "12", "21"}
        if (old[1:2] == new[1:2] == "/" and old[0] + new[0] in prefixes
                and old[2:] == new[2:] and old[2:]):
            return old[2:], old, new
        if old == new and old:
            return old, old, new
    raise PatchError("Conflicting Git paths or unsupported file rename")


def _unified_target(src, dest, git, anchored=False):
    def decode(match):
        raw = match[1] if git or match[2] else match[1].rstrip()
        return _git_name(raw)

    old, new = decode(src), decode(dest)
    if old == new == "/dev/null":
        raise PatchError("Expected a file path in unified diff headers")
    names = [name for name in (old, new) if name != "/dev/null"]
    if git is not None:
        target, before, after = git
        for name, expected in ((old, before), (new, after)):
            if name not in (expected, target, "/dev/null", "a/" + target, "b/" + target):
                raise PatchError("Conflicting Git and unified diff paths")
        return target
    if (old.startswith(("a/", "b/")) and new.startswith(("a/", "b/"))
            and old[2:] != new[2:]):
        raise PatchError("Conflicting unified diff paths")
    target = re.sub("^[ab]/", "", names[-1])
    if anchored and any(re.sub("^[ab]/", "", name) != target for name in names):
        raise PatchError("Conflicting unified diff paths")
    if not target:
        raise PatchError("Missing unified diff path")
    return target


def _envelope_groups(lines):
    """Translate directives to per-file sections before any apply can start."""
    diffs = []
    inside = False
    operation = path = None
    body = []

    def finish():
        if operation == "Add":
            if any(not line.startswith("+") for line in body):
                raise PatchError("Expected + lines in Add File")
            section = ["--- /dev/null", f"+++ b/{path}"]
            if body:
                # Add File requires a leading + even for literal + lines.
                # Carry this distinction when exposing the unified patch.
                label = " *** Add File" if any(re.match(r"^\+\+(?!\+)", line) for line in body) else ""
                section.extend([f"@@ -0,0 +1,{len(body)} @@{label}", *body])
        elif operation == "Delete":
            if body:
                raise PatchError("Unexpected Delete File contents")
            section = [f"--- a/{path}", "+++ /dev/null"]
        elif operation == "Update":
            if not any(line.startswith(("-", "+")) for line in body):
                raise PatchError("Empty Update File")
            section = body if body[0].startswith("@@") else ["@@", *body]
        else:
            return
        diffs.append((path, "\n".join(section)))

    for line in lines:
        marker = line.rstrip()
        if marker == "*** Begin Patch":
            if inside:
                raise PatchError("Nested Begin Patch")
            inside = True
        elif inside:
            directive = re.fullmatch(r"\*\*\* (Add|Delete|Update) File:(.*)", marker)
            if marker == "*** End Patch" or directive:
                finish()
                body = []
                if directive:
                    operation, path = directive[1], directive[2].strip()
                    if not path or "\t" in path or "\0" in path:
                        raise PatchError("Invalid file path in patch envelope")
                else:
                    inside, operation, path = False, None, None
            elif marker == "*** End of File" and operation == "Update":
                continue
            elif not operation or marker.startswith("***"):
                raise PatchError("Unexpected patch directive")
            else:
                # Named hunk labels are hints, not numeric line coordinates.
                body.append("@@" if line.startswith("@@") and not _HUNK_HEADER_RE.match(line) else line)
    if inside:
        raise PatchError("Missing End Patch")
    return _group_sections(diffs)


def _patch_groups(diff_text, *, anchored=False):
    groups = _parse_groups(diff_text, anchored)
    if anchored:
        from ._hunks import check_sections
        check_sections(diff_text, groups)
    return groups


def _parse_groups(diff_text, anchored):
    edits = read_edit_blocks(diff_text)
    if edits is not None:
        groups = _group_sections((e.path, e.patch) for e in edits)
        return [(path, ["\n".join(blocks)]) for path, blocks in groups]
    diff_text = _prefer_fenced_diff_blocks(diff_text)

    lines = _content_lines(diff_text, _literal_cr(diff_text))
    diffs = []
    path = None
    section = []

    if any(line.rstrip() == "*** Begin Patch" for line in lines):
        return _envelope_groups(lines)

    def finish():
        if path is not None:
            if implicit_deletion:
                section.insert(1, "+++ /dev/null")
            diffs.append((path, "\n".join(section)))

    implicit_deletion = False
    git_preamble = None
    in_hunk = False
    i = 0
    while i < len(lines):
        line = lines[i]
        # Restore a missing old marker only with a paired header and hunk.
        # The normal path checks still reject a conflicting filename.
        if (line.startswith("a/") and i + 2 < len(lines)
                and lines[i + 1].startswith("+++ b/") and lines[i + 2].startswith("@@")):
            line = "--- " + line
        git = _git_target(line)
        if git is not None:
            finish()
            implicit_deletion = False
            path, section = git[0], []
            git_preamble, in_hunk = git, False
        elif line.startswith("@@"):
            git_preamble, in_hunk = None, True
            # In a counted hunk even paired ---/+++ lines can be payload.
            end = _counted_hunk_end(lines, i)
            if end is not None:
                section.extend(lines[i:end])
                i, in_hunk = end, False
                continue
        else:
            if git_preamble and line.startswith(("rename from ", "rename to ", "copy from ", "copy to ",
                                                 "GIT binary patch", "Binary files ")):
                raise PatchError("File rename, copy and binary patches are unsupported")
            if git_preamble and re.fullmatch(r"deleted file mode [0-7]+", line):
                implicit_deletion = True
            src = re.match(r'^-{2,3}\s+([^\t]+)(\t?)', line)
            dest = re.match(r'^\+{2,3}\s+([^\t]+)(\t?)', lines[i + 1]) if i + 1 < len(lines) else None
            # A following hunk also identifies file boundaries in LLM diffs
            # with a bare @@ or an inaccurate line count.
            next_hunk = i + 2 < len(lines) and lines[i + 2].startswith("@@")
            if src and dest and (not in_hunk or next_hunk):
                if not git_preamble:
                    finish()
                    section = []
                path = _unified_target(src, dest, git_preamble, anchored)
                implicit_deletion = False
                section.extend([line, lines[i + 1]])
                git_preamble, in_hunk = None, False
                i += 2
                continue
        section.append(line)
        i += 1
    finish()
    return _group_sections(diffs)


# ---------------------------------------------------------------------------
# In-memory appliers used by smartapply before (and as a check on) the LLM.
# ---------------------------------------------------------------------------

_HUNK_HEADER_RE = re.compile(
    r"^@@(?: -(\d+)(?:,(\d+))?)?(?: \+(\d+)(?:,(\d+))?)? @@"
)
_AMBIGUOUS = object()


def _hunk_offset(header):
    # With zero old lines, the coordinate names the line before the insertion.
    return max(0, int(header[1] or 1) - (0 if header[2] == "0" else 1))


def _counted_hunk_end(lines, start):
    """Skip a complete counted hunk; use the lenient parser for inaccurate ranges."""
    header = _HUNK_HEADER_RE.match(lines[start])
    if not header or header[1] is None or header[3] is None:
        return None
    if any(len(n or "") > 32 for n in header.groups()):
        return None
    old, new = int(header[2] or 1), int(header[4] or 1)
    i = start + 1
    while old or new:
        if i >= len(lines) or not lines[i] or lines[i][0] not in " +-\\":
            return None
        prefix = lines[i][0]
        if prefix in " -":
            old -= 1
        if prefix in " +":
            new -= 1
        if old < 0 or new < 0:
            return None
        i += 1
    return i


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


def _trivial_key(line):
    """Identity ignoring whitespace and trailing semicolons.

    `TIMEOUT = 30` and `TIMEOUT=30` are the same line, as are `res.json(user)`
    and `res.json(user);`. The comparison is case-sensitive, so `False` and
    `false` stay different.
    """
    collapsed = re.sub(r"\s+", "", line or "")
    while collapsed.endswith(";"):
        collapsed = collapsed[:-1]
    return collapsed


def _same_trivial(a, b):
    return a == b or _trivial_key(a) == _trivial_key(b)


def _context_anchor_score(diff_line, file_line):
    """How confidently `diff_line` is a trivial drift of `file_line`.

    1.0 means whitespace/semicolons only. Otherwise a sequence ratio, so a
    drifted path or a missing `await` can still count as that context line.
    """
    if _same_trivial(diff_line, file_line):
        return 1.0
    left = _trivial_key(diff_line)
    right = _trivial_key(file_line)
    if len(left) < 4 or len(right) < 4:
        return 0.0
    return difflib.SequenceMatcher(None, left, right).ratio()


def _lines_match(diff_line, file_line):
    """True when a model line is the file line or a trivial drift of it."""
    return (
        _same_trivial(diff_line, file_line)
        or _context_anchor_score(diff_line, file_line) >= _CONTEXT_ANCHOR_MIN
    )


def _apply_ident_map(text, mapping):
    if not mapping:
        return text

    def repl(match):
        return mapping.get(match.group(0), match.group(0))

    return _IDENT_RE.sub(repl, text)


# ECMAScript whitespace. The rename threshold in the JS runtime is measured
# over UTF-16 code units, including both units of each astral character.
_JS_SPACE = re.compile(r"[\t-\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]+")


def _rename_anchor_score(diff_line, file_line):
    left = _JS_SPACE.sub("", diff_line).rstrip(";")
    right = _JS_SPACE.sub("", file_line).rstrip(";")
    if left == right:
        return 1.0
    # An unsigned-short view compares one UTF-16 unit at a time.
    left = memoryview(left.encode("utf-16-le", "surrogatepass")).cast("H")
    right = memoryview(right.encode("utf-16-le", "surrogatepass")).cast("H")
    if min(len(left), len(right)) < 4:
        return 0.0
    return difflib.SequenceMatcher(None, left, right, autojunk=False).ratio()


def _ident_map_for_lines(
    lines, ops, start=0, end=None, *, score_line=_context_anchor_score, conflicts=None
):
    """Map drifted diff identifiers onto the names the file actually uses.

    A context line pairs with a file line only when they are the best match
    near the edit and contain the same number of identifiers, so
    `database.get(user_id)` can teach `user_id` → `uid` without rewriting
    unrelated lines. Conflicting mappings are dropped.
    """
    if end is None:
        end = len(lines)
    start = max(0, start)
    end = min(len(lines), end)
    mapping = {}
    if conflicts is None:
        conflicts = set()
    for kind, text in ops:
        if kind != "context" or _is_ellipsis(text):
            continue
        best_i = None
        best_s = _IDENT_PAIR_MIN
        for i in range(start, end):
            score = score_line(text, lines[i])
            if score > best_s:
                best_s = score
                best_i = i
        if best_i is None:
            continue
        diff_ids = _IDENT_RE.findall(text)
        file_ids = _IDENT_RE.findall(lines[best_i])
        if len(diff_ids) != len(file_ids):
            continue
        for src, dst in zip(diff_ids, file_ids):
            if src == dst:
                continue
            prev = mapping.get(src)
            if prev is None:
                mapping[src] = dst
            elif prev != dst:
                conflicts.add(src)
    for src in conflicts:
        mapping.pop(src, None)
    # A context guess must not undo a rename the +/- rows explicitly request.
    if mapping:
        removed = {name for kind, text in ops if kind == "del" for name in _IDENT_RE.findall(text)}
        added = {name for kind, text in ops if kind == "add" for name in _IDENT_RE.findall(text)}
        for src, dst in list(mapping.items()):
            if dst in removed and dst not in added and src not in removed:
                del mapping[src]
    return mapping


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


def _parse_hunks_detailed(patch, strict_headers, *, literal_plus=False):
    """Parse hunks, keeping `\\ No newline` markers and `@@` new-line counts.

    Returns a list of (hint, ops, new_count) where each op is a
    (kind, text, no_newline) triple — no_newline records that a
    `\\ No newline at end of file` marker annotated the op — and new_count
    is the hunk header's declared `+` line count (None when the header
    carries no usable numbers). Returns None when the patch cannot be
    parsed, or `_AMBIGUOUS` for a doubled '+' line.
    """
    lines = _content_lines(patch, _literal_cr(patch))
    literal_plus = literal_plus or _GIT_INDEX.search(patch) is not None
    hunks = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line.lstrip().startswith("@@"):
            i += 1
            continue
        header = line.strip()
        new_count = None
        if header == "@@":
            hint = 0
        else:
            match = _HUNK_HEADER_RE.match(header)
            if match:
                if any(len(n or "") > 32 for n in match.groups()):
                    return None
                hint = _hunk_offset(match)
                if match.group(3) is not None:
                    new_count = int(match.group(4)) if match.group(4) else 1
            elif strict_headers:
                return None
            else:
                # "@@ ... @@" and other sloppy headers: ignore the numbers.
                hint = 0
        ops = []
        i += 1
        while i < len(lines) and not lines[i].startswith("@@"):
            kind, text = _body_op(lines[i])
            if kind == "skip":
                # The only skipped lines are "\ No newline" markers; one
                # annotates the previous body line.
                if lines[i].startswith("\\") and ops:
                    ops[-1][2] = True
                i += 1
                continue
            if kind == "ambiguous":
                if not literal_plus and not header.endswith("@@ *** Add File"):
                    return _AMBIGUOUS
                kind, text = "add", lines[i][1:]
            ops.append([kind, text, False])
            i += 1
        if ops or strict_headers:
            hunks.append((hint, ops, new_count))
    # A parsed file header without text hunks is a clean content no-op in JS.
    if not hunks and not (strict_headers and re.match(r"^(?:diff --git |a/|---?\s)", patch)):
        return None
    return hunks


def _parse_hunks(patch, strict_headers):
    """Parse hunks from a single-file patch.

    Returns a list of (hint, ops), None when the patch cannot be applied by
    this parser, or `_AMBIGUOUS` for a doubled '+' line. Callers must not
    guess at ambiguous lines.
    """
    detailed = _parse_hunks_detailed(patch, strict_headers)
    if detailed is None or detailed is _AMBIGUOUS:
        return detailed
    return [
        (hint, [(kind, text) for kind, text, _no_newline in ops])
        for hint, ops, _new_count in detailed
    ]


def _source_endings(original, literal_cr):
    if literal_cr:
        return lambda index: "\n"
    endings = _LINE_BREAK.findall(original)

    def ending(index):
        if index < len(endings):
            return endings[index]
        return endings[-1] if endings else "\n"

    return ending


def _join_output(rows, unterminated, literal_cr):
    if rows and unterminated:
        rows[-1] = rows[-1][:-1] if literal_cr else rows[-1].rstrip("\r\n")
    return "".join(rows)


def _find_block(lines, block, min_pos, hint):
    """Index of `block` in `lines` at or after min_pos, nearest to hint."""
    if not block:
        return min(max(hint, min_pos), len(lines))
    best = None
    last = len(lines) - len(block)
    for pos in range(min_pos, last + 1):
        if lines[pos:pos + len(block)] == block:
            if best is None or abs(pos - hint) < abs(best - hint):
                best = pos
    return best


def apply_patch_to_content(original_content: str | None, patch: str) -> str | None:
    """Apply one file's unified diff to a string. None if it does not fit.

    Hunks are located by matching context and deletion lines, not by trusting
    `@@` line numbers (LLM diffs often get those wrong). The `@@` start is
    only a hint when the same block occurs more than once. Context must match
    exactly, so a wrong-context hunk returns None instead of rewriting the
    file with the diff's context text.
    """
    edits = read_edit_blocks(patch, single_file=True)
    if edits is not None:
        return apply_edit_blocks(original_content or "", edits)
    content = original_content
    try:
        for section in _single_file_sections(patch):
            operation = _check_file_operation(content, section)
            if operation is not None:
                _, content = operation
                continue
            content = _apply_unified(content or "", section, exact_positions=False)
            if content is None:
                return None
    except PatchError:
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


def _independent_replacements(lines, ops):
    """Can each separate replacement be located by a unique deleted line?

    A single contiguous edit is already covered by _locate_hunk. When a
    generator groups several replacements in one hunk, require a substantial
    exact anchor for *each*, in addition to the unique, exact interior.
    """
    counts = Counter(lines)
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
            anchor |= kind == "del" and len(text.strip()) >= 12 and counts[text] == 1
    # Caller guarantees three context lines at both ends.
    return edits >= 2


def _unique_edge_position(lines, ops, cursor):
    """Locate a hunk by exact source text, tolerating one outer context line.

    Only used by the opt-in CLI fallback. Never relax a deletion, an inner
    context line or a line immediately next to a change. Repeated interiors
    are ambiguous even if the header points to one of them.
    """
    if not ops or any(marker for _, _, marker in ops):
        return None
    block = [text for kind, text, _ in ops if kind != "add"]
    if not block:
        return None

    def unique(rows):
        position = None
        for i in range(len(lines) - len(rows) + 1):
            if lines[i] == rows[0] and lines[i:i + len(rows)] == rows:
                if position is not None:
                    return None
                position = i
        return position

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
            or _independent_replacements(lines, ops)):
        return None
    # Only the already-checked context is reconciled. The ordinary applier
    # still verifies every source line and preserves the original endings.
    ops[0 if i == 0 else -1][1] = source
    return start


def _grouped_context_position(lines, ops, cursor, first, end):
    """Recover one omitted substring in context between separate replacements."""
    if min(first, len(ops) - end) < 3:
        return None
    counts = Counter(lines)

    def anchor(text):
        return len(text.strip()) >= 16 and counts[text] == 1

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

    start = lines.index(ops[first][1]) - first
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
    index, source = mismatch
    quoted = ops[index][1]
    if not len(quoted) < len(source) <= 1024:
        return None
    # Keep a substantial literal prefix and suffix. When they overlap,
    # leave at least eight characters before any trailing padding.
    cut = min(len(os.path.commonprefix((quoted, source))), len(quoted.rstrip()) - 8)
    if cut < 16 or len(quoted[:cut].lstrip()) < 16 or not source.endswith(quoted[cut:]):
        return None
    ops[index][1] = source
    return start


def _anchored_context_position(lines, ops, cursor):
    """Reconcile one stale context row around well-anchored edits.

    This opt-in fallback uses line identity, never a similarity score or
    line-number hint. Each side must independently identify the same span.
    """
    if not ops or any(marker for _, _, marker in ops):
        return None
    changes = [i for i, (kind, _, _) in enumerate(ops) if kind != "context"]
    if not changes:
        return None
    first, end = changes[0], changes[-1] + 1
    trailing = len(ops) - end
    if end - first != len(changes):
        return _grouped_context_position(lines, ops, cursor, first, end)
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
    # Index only substantial rows requested by the hunk. A duplicate
    # anywhere in the file disqualifies that line as an anchor.
    wanted = {s for s in block if len(s.strip()) >= 16}
    positions = {}
    for i, text in enumerate(lines):
        if text in wanted:
            positions[text] = i if text not in positions else None
    if removed and not any(positions.get(s) is not None for s in removed):
        return None

    matches = []
    for skip in skips:
        anchors = [j for j, s in enumerate(block) if j != skip and positions.get(s) is not None]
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
    index = skip if skip < first else skip - len(block)
    ops[index][1] = lines[start + skip]
    return start


def _apply_unified(original_content, patch, *, exact_positions, edge_context=False, anchored_context=False):
    # The disk applier requires the declared position and reads '+' literally.
    # In-memory smartapply can relocate a hunk and defers ambiguous doubled '+'.
    parsed = _parse_hunks_detailed(patch, strict_headers=True, literal_plus=exact_positions)
    if parsed is None or parsed is _AMBIGUOUS:
        return None

    literal_cr = _literal_cr(patch)
    return _replay_hunks(original_content, parsed, literal_cr, exact_positions=exact_positions,
                         edge_context=edge_context, anchored_context=anchored_context)


def _replay_hunks(original_content, parsed, literal_cr, *, exact_positions, edge_context=False,
                  anchored_context=False):
    """Replay checked operations against one source snapshot, preserving its line endings."""
    lines = _content_lines(original_content, literal_cr)
    ending = _source_endings(original_content, literal_cr)
    # Whether the assembled output ends without a trailing newline is a
    # property of the last line emitted, mirroring applyPatchToFile in the
    # JS sibling: true when that line carries a "\ No newline" marker, or
    # when it is the original's own last line carried over verbatim and the
    # original itself had no trailing newline.
    original_no_trailing = bool(original_content) and not original_content.endswith("\n" if literal_cr else ("\n", "\r"))
    new_lines = []
    ends_without_newline = False

    def push_original(k):
        nonlocal ends_without_newline
        new_lines.append(lines[k] + ending(k))
        ends_without_newline = k == len(lines) - 1 and original_no_trailing

    cursor = 0
    for hint, ops, new_count in parsed:
        # Git's "last line loses its trailing newline" pattern is canonically
        # a del/add pair with identical text plus "\ No newline" markers.
        # Sloppy diffs write the old copy as *context* instead, leaving a
        # trailing `+<line>` that duplicates the last context line. When the
        # final op is such a no-newline add restating the last context line
        # across only deletions, and the @@ header's new-line count confirms
        # the collapsed reading (one line fewer than the literal reading),
        # drop the redundant add — it only re-states the kept line's newline
        # status. (Mirrors the same rule in the JS sibling; P3.)
        if new_count is not None and ops:
            last = ops[-1]
            if last[0] == "add" and last[2]:
                ctx_idx = -1
                j = len(ops) - 2
                while j >= 0:
                    if ops[j][0] == "context":
                        ctx_idx = j
                        break
                    if ops[j][0] != "del":
                        break
                    j -= 1
                if ctx_idx != -1 and ctx_idx < len(ops) - 2 and ops[ctx_idx][1] == last[1]:
                    literal_new_count = sum(1 for kind, _text, _nl in ops if kind != "del")
                    if new_count == literal_new_count - 1:
                        ops.pop()
        if exact_positions:
            if not cursor <= hint <= len(lines):
                diagnostic_logger(logging.getLogger(__name__)).info("Hunk start index outside remaining file")
                return None
            pos = hint
        elif edge_context:
            pos = _unique_edge_position(lines, ops, cursor)
            if pos is None and anchored_context:
                pos = _anchored_context_position(lines, ops, cursor)
        else:
            block = [text for kind, text, _nl in ops if kind != "add"]
            pos = _find_block(lines, block, cursor, hint)
        if pos is None:
            return None
        for k in range(cursor, pos):
            push_original(k)
        idx = removed_start = pos
        added = 0
        for kind, text, no_newline in ops:
            if kind == "add":
                source = min(removed_start + added, idx - 1) if idx > removed_start else max(0, idx - 1)
                new_lines.append(text + ending(source))
                added += 1
                ends_without_newline = bool(no_newline)
                continue
            if idx >= len(lines) or lines[idx] != text:
                label = "Context" if kind == "context" else "Removal"
                actual = lines[idx] if idx < len(lines) else "<EOF>"
                diagnostic_logger(logging.getLogger(__name__)).info(
                    "%s line mismatch. Expected: %s Got: %s", label, text, actual
                )
                return None
            if kind == "context":
                push_original(idx)
                if no_newline:
                    ends_without_newline = True
                removed_start, added = idx + 1, 0
            elif added:
                removed_start, added = idx, 0
            idx += 1
        cursor = idx
    for k in range(cursor, len(lines)):
        push_original(k)
    return _join_output(new_lines, ends_without_newline, literal_cr)


def _shift_indent(text, delta):
    if delta >= 0:
        return " " * delta + text
    return text[-delta:] if text.startswith(" " * -delta) else None


def _indent_deltas(lines, ops):
    """Try literal text first, then uniform leading-space shifts in JS order."""
    indents = defaultdict(dict)
    for line in lines:
        body = line.lstrip(" \t")
        indents[body][line[:len(line) - len(body)]] = None
    deltas = {0: None}
    for kind, text in ops:
        if kind == "add":
            continue
        body = text.lstrip(" \t")
        prefix = text[:len(text) - len(body)]
        for indent in indents.get(body, ()):
            delta = len(indent) - len(prefix)
            if _shift_indent(prefix, delta) == indent:
                deltas[delta] = None
    return deltas


def _align_rename_hunk(positions, eof, ops, delta, hint):
    """Find the best start at this indent, requiring every deletion to fit.

    Work backwards. scores[i] is the most context the remaining operations
    can keep starting at file line i, or -1 if a deletion cannot match.
    Record tied context as matched so replay keeps the earliest such line.
    """
    scores = {}
    default_score = 0
    keep = {}
    shifted = [(kind, _shift_indent(text, delta)) for kind, text in ops]
    starts = set()
    for index in reversed(range(len(shifted))):
        kind, text = shifted[index]
        if kind == "add":
            if text is None:
                return None
            starts.add(eof)
            continue
        matches = positions.get(text, ())
        starts.update(matches)
        if kind == "del":
            scores = {i: scores.get(i + 1, default_score) for i in matches}
            default_score = -1
            continue
        keep[index] = set()
        # Positions are ascending. scores[i + 1] still refers to the suffix.
        for i in matches:
            suffix = scores.get(i + 1, default_score)
            if suffix >= 0 and suffix + 1 >= scores.get(i, default_score):
                keep[index].add(i)
                scores[i] = suffix + 1

    if not starts:
        return None
    start = max(starts, key=lambda i: (scores.get(i, default_score), -abs(i - hint), -i))
    matched = scores.get(start, default_score)
    if matched < 0:
        return None
    end = start
    replacement = []
    for index, (kind, text) in enumerate(shifted):
        if kind == "add":
            replacement.append((kind, text, max(start, end - 1)))
        elif kind == "del":
            end += 1
        elif end in keep[index]:
            replacement.append((kind, text, end))
            end += 1
    return matched, start, end, replacement


def _locate_rename_hunk(lines, ops, cursor, hint):
    has_context = any(kind == "context" for kind, _ in ops)
    has_del = any(kind == "del" for kind, _ in ops)
    if not has_context and not has_del:
        at = min(max(cursor, hint), len(lines))
        return at, at, [(kind, text, max(0, at - 1)) for kind, text in ops]
    if not has_del and all(kind == "context" for kind, _ in ops):
        return cursor, cursor, []

    positions = defaultdict(list)
    for i in range(cursor, len(lines)):
        positions[lines[i]].append(i)
    best = None
    best_rank = None
    for delta in _indent_deltas(lines, ops):
        candidate = _align_rename_hunk(positions, len(lines), ops, delta, hint)
        if candidate is None:
            continue
        matched, start, end, replacement = candidate
        rank = (matched, -abs(start - hint), -start)
        if best_rank is None or rank > best_rank:
            best_rank = rank
            best = candidate
        if delta == 0:
            break  # A literal alignment outranks any shifted alignment.
    if best is None or (not has_del and best[0] == 0):
        return None
    return best[1:]


def apply_adapted_identifiers(original_content: str | None, patch: str) -> str | None:
    """Apply an anchored edit only if drifted context renames an added identifier.

    Mirrors applyAdaptedIdentifiers in JS. Hints break ties between equally
    good anchors. All hunks must fit before any result is returned.
    """
    # Only the strict applier tracks which emitted line an EOF marker annotates.
    if "\\ No newline at end of file" in _split_lines(patch):
        return None
    parsed = _parse_hunks(patch, strict_headers=False)
    if not parsed or parsed is _AMBIGUOUS:
        return None
    original = original_content or ""
    literal_cr = _literal_cr(patch)
    lines = _content_lines(original, literal_cr)
    ending = _source_endings(original, literal_cr)
    source_unterminated = not original.endswith("\n" if literal_cr else ("\n", "\r"))
    pieces = []
    unterminated = False
    cursor = 0
    adapted = False
    for hint, ops in parsed:
        located = _locate_rename_hunk(lines, ops, cursor, hint)
        if located is None:
            return None
        start, end, replacement = located
        mapping = _ident_map_for_lines(
            lines, ops, start - 40, end + 40, score_line=_rename_anchor_score
        )
        pieces.extend(lines[i] + ending(i) for i in range(cursor, start))
        if start > cursor:
            unterminated = start == len(lines) and source_unterminated
        for kind, text, source in replacement:
            mapped = _apply_ident_map(text, mapping) if kind == "add" else text
            adapted |= mapped != text
            pieces.append(mapped + ending(source))
            unterminated = kind == "context" and source == len(lines) - 1 and source_unterminated
        cursor = end
    if not adapted:
        return None
    pieces.extend(lines[i] + ending(i) for i in range(cursor, len(lines)))
    if cursor < len(lines):
        unterminated = source_unterminated
    return _join_output(pieces, unterminated, literal_cr)


def _locate_hunk(lines, ops, min_pos):
    """Locate a single contiguous edit. Distinct, equally good sites are ambiguous."""
    changed = [i for i, (kind, _) in enumerate(ops) if kind != "context"]
    first, last = changed[0], changed[-1]
    if any(kind == "context" for kind, _ in ops[first:last + 1]):
        return None
    removed = [text for kind, text in ops if kind == "del"]
    added = [text for kind, text in ops if kind == "add"]
    before = [text for _, text in ops[:first]]
    after = [text for _, text in ops[last + 1:]]
    # Ignore outer indentation and a trailing semicolon on deletions. Internal
    # whitespace can be significant (e.g. inside a string literal).
    def body(line):
        return line.strip(" \t").rstrip(";")

    bodies = [body(text) for text in removed]
    candidates = []
    for i in range(min_pos, len(lines) - len(removed) + 1):
        if all(body(lines[i + j]) == text for j, text in enumerate(bodies)):
            candidates.append(i)
            if len(candidates) > 32:
                return None
    if not candidates:
        return None

    def confirmations(contexts, start, end):
        count = 0
        for text in contexts:
            if _is_ellipsis(text):
                continue
            for i in range(start, end):
                if _rename_anchor_score(text, lines[i]) == 1:
                    count += 1
                    start = i + 1
                    break
        return count

    if len(candidates) > 1:
        scores = [confirmations(before, min_pos, i)
                  + confirmations(after, i + len(removed), len(lines)) for i in candidates]
        best = max(scores)
        if scores.count(best) != 1:
            return None
        start = candidates[scores.index(best)]
    else:
        start = candidates[0]
    end = start + len(removed)

    # Infer one indentation change from the deletion. For example, moving
    # eight leading spaces to twelve adds four spaces to each inserted line.
    def indent(line):
        return line[:len(line) - len(line.lstrip(" \t"))]

    old_prefix, new_prefix = indent(removed[0]), indent(lines[start])
    while old_prefix and new_prefix and old_prefix[-1] == new_prefix[-1]:
        old_prefix, new_prefix = old_prefix[:-1], new_prefix[:-1]

    def translated(text):
        return new_prefix + text[len(old_prefix):] if text.startswith(old_prefix) else None

    if any(translated(indent(text)) != indent(lines[start + j]) for j, text in enumerate(removed)):
        return None
    conflicts = set()
    mapping = _ident_map_for_lines(
        lines, ops, start - 40, end + 40,
        score_line=_rename_anchor_score, conflicts=conflicts,
    )
    replacement = []
    for text in added:
        if conflicts.intersection(_IDENT_RE.findall(text)):
            return None
        shifted = translated(text) if text else ""
        if shifted is None:
            return None
        replacement.append((_apply_ident_map(shifted, mapping), min(start + len(replacement), end - 1)))
    return start, end, replacement


def _insertion_sites(lines, ops, min_pos, backwards=False):
    """Align context in either direction. Record each addition's file boundary."""
    pending = []
    sites = []
    contexts = matched = 0
    last = None
    for kind, text in (reversed(ops) if backwards else ops):
        if kind == "add":
            pending.append(text)
            continue
        if _is_ellipsis(text):
            continue
        contexts += 1
        if backwards:
            indexes = range((len(lines) if last is None else last) - 1, min_pos - 1, -1)
        else:
            indexes = range(min_pos if last is None else last + 1, len(lines))
        best = None
        best_score = _CONTEXT_ANCHOR_MIN
        for i in indexes:
            score = _rename_anchor_score(text, lines[i])
            if score >= _CONTEXT_ANCHOR_MIN and (best is None or score > best_score):
                best, best_score = i, score
                if score == 1:
                    break
        if best is None:
            continue
        matched += 1
        last = best
        if pending:
            sites.extend([(best + int(backwards), line) for line in pending])
            pending = []
    if not matched or matched * 2 < contexts:
        return None
    sites.extend([(last + int(not backwards), line) for line in pending])
    return list(reversed(sites)) if backwards else sites


def _apply_context_anchored_adds(lines, ops, min_pos):
    sites = _insertion_sites(lines, ops, min_pos)
    if not sites or sites != _insertion_sites(lines, ops, min_pos, backwards=True):
        return None
    start = cursor = sites[0][0]
    replacement = []
    for boundary, text in sites:
        replacement.extend((lines[i], i) for i in range(cursor, boundary))
        replacement.append((text, max(0, boundary - 1)))
        cursor = boundary
    return start, cursor, replacement


def _locate_edit(lines, ops, min_pos):
    """Locate one hunk. Deletions win; pure additions use drifted context."""
    if any(kind == "del" for kind, _text in ops):
        return _locate_hunk(lines, ops, min_pos)
    if any(kind == "add" for kind, _text in ops):
        return _apply_context_anchored_adds(lines, ops, min_pos)
    return (min_pos, min_pos, [])


def apply_changes_only(original_content: str | None, patch: str) -> str | None:
    """Apply only the diff's '+' and '-' lines. None if that is not safe.

    A contiguous deletion block must have a unique best site. The added
    lines inherit its indentation. A pure insertion needs the same boundary
    when its context is aligned in both directions. Matched context always
    comes from the original file.
    """
    if original_content is None:
        original_content = ""
    edits = read_edit_blocks(patch, single_file=True)
    if edits is not None:
        return apply_edit_blocks(original_content, edits)
    # Only the strict applier tracks which emitted line an EOF marker annotates.
    if "\\ No newline at end of file" in _split_lines(patch):
        return None
    parsed = _parse_hunks(patch, strict_headers=False)
    if not parsed or parsed is _AMBIGUOUS:
        return None

    literal_cr = _literal_cr(patch)
    lines = _content_lines(original_content, literal_cr)
    ending = _source_endings(original_content, literal_cr)
    pieces = []
    cursor = 0
    for _hint, ops in parsed:
        located = _locate_edit(lines, ops, cursor)
        if located is None:
            return None
        start, end, replacement = located
        if start < cursor:
            return None
        pieces.extend(lines[i] + ending(i) for i in range(cursor, start))
        pieces.extend(text + ending(source) for text, source in replacement)
        cursor = end
    pieces.extend(lines[i] + ending(i) for i in range(cursor, len(lines)))
    unterminated = not original_content.endswith("\n" if literal_cr else ("\n", "\r"))
    return _join_output(pieces, unterminated, literal_cr)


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
                    if neighbor == "context" and context.strip():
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


def llm_output_respects_diff(original: str | None, updated: str | None, patch: str) -> bool:
    """Check a model rewrite against a parseable diff's +/- line allowances.

    Surviving lines keep their text and relative order. Fuzzy matching only
    applies to lines the diff adds or deletes. Malformed hunks still use the
    separate collapse guard.
    """
    if updated is None:
        return False
    hunks = _parse_hunks(patch, strict_headers=False)
    if not hunks or hunks is _AMBIGUOUS:
        return True
    old = (original or "").splitlines()
    new = updated.splitlines()
    clean = apply_patch_to_content(original, patch)
    if clean is not None:
        return clean.splitlines() == new

    deletions = Counter(_model_deletions(hunks, old))
    added_lines = []
    for _hint, ops in hunks:
        ident_map = _ident_map_for_lines(old, ops)
        added_lines.extend(_apply_ident_map(text, ident_map) for kind, text in ops if kind == "add")
    additions = Counter(map(_change_key, added_lines))

    i = j = 0
    while i < len(old) or j < len(new):
        if i < len(old) and j < len(new) and old[i] == new[j]:
            i += 1
            j += 1
        elif j < len(new) and additions[key := _change_key(new[j])] > 0:
            additions[key] -= 1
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
        for line in added_lines:
            key = _change_key(line)
            if deletions[line] and present[line] and additions[key]:
                present[line] -= 1
                deletions[line] -= 1
                additions[key] -= 1
    return not any(deletions.values()) and not any(additions.values())


def output_collapsed(original: str | None, updated: str | None, patch: str | None) -> bool:
    """True when model output is empty or drastically shorter than the file.

    A diff that deletes the file (`+++ /dev/null`) may remove every line.
    Otherwise an empty rewrite is refused, as is one that keeps less than
    half of the non-whitespace text the diff itself would leave behind.
    """
    if patch and is_deletion_patch(patch):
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


