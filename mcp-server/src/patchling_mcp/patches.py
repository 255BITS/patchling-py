"""Validate every destination before applying unified text diffs in isolation."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

from patchling import DEFAULT_MODEL, IncompleteCompletionError, SmartApplyError, apply_anchored, core, plan_anchored
from patchling.applydiff import (
    apply_patch_to_content,
    llm_output_respects_diff,
    output_collapsed,
)

from .workspace import MAX_BYTES, check_path

_METADATA = re.compile(
    r"(?:index [0-9a-f]+\.\.[0-9a-f]+(?: 100(?:644|755))?|"
    r"new file mode 100644|deleted file mode 100(?:644|755))"
)
_HUNK = re.compile(r"@@(?: -(\d+)(?:,(\d+))? \+\d+(?:,(\d+))? @@(?: .*)?)?\Z")


@dataclass
class Patch:
    path: str
    create: bool
    delete: bool
    body: str
    last: bool = False  # Nothing marks its end, so that rows can be missing.
    index: str = ""  # The Git line with both hashes, if the counts fit too.

    def diff(self, fenced=True):
        """The edit of one file. A closed fence tells the library that it is complete.

        An `index` line tells it that Git wrote the hunks, so that `++ text` adds `+ text`.
        """
        old = "/dev/null" if self.create else "a/file"
        new = "/dev/null" if self.delete else "b/file"
        git = f"diff --git a/file b/file\n{self.index}\n" if self.index else ""
        text = f"{git}--- {old}\n+++ {new}\n{self.body}"
        return f"```diff\n{text}```\n" if fenced else text


class LocalMismatch(ValueError):
    """No local matcher could place an edit. The details never include file text."""

    def __init__(self, path, code, reason=None, source_line=None):
        detail = f": {reason}" if reason else ""
        line = f" at source line {source_line}" if source_line else ""
        super().__init__(f"The patch does not match {path!r} ({code}{detail}{line})")
        self.details = {"code": code, "path": path, "reason": reason, "source_line": source_line}


def parse(diff, scope):
    if len(diff.encode("utf-8")) > MAX_BYTES or "\x00" in diff:
        raise ValueError("Expected a text diff within the size limit")
    # Uniform CRLF framing is transport syntax. With LF headers, a CR
    # carried by a hunk line is part of that file and must reach the matcher.
    if not re.search(r"^(?:diff --git |--- |@@)[^\r\n]*\n", diff, re.M):
        diff = diff.replace("\r\n", "\n")
    lines = diff.strip("\n").split("\n")
    fenced = lines[0] == "```diff" and lines[-1] == "```"
    if fenced:
        lines = lines[1:-1]
    result = {}
    i = 0
    while i < len(lines):
        if not lines[i]:
            i += 1
            continue
        git_header = None
        index = ""
        if lines[i].startswith(("diff --git ", "a/")):
            git_header = lines[i].removeprefix("diff --git ")
            i += 1
            while i < len(lines) and _METADATA.fullmatch(lines[i]):
                index = lines[i] if lines[i].startswith("index ") else index
                i += 1
        if (
            i + 1 >= len(lines)
            or not lines[i].startswith("--- ")
            or not lines[i + 1].startswith("+++ ")
        ):
            raise ValueError("Expected paired --- and +++ unified diff headers")
        old = lines[i][4:].split("\t", 1)[0]
        new = lines[i + 1][4:].split("\t", 1)[0]
        create, delete = old == "/dev/null", new == "/dev/null"
        names = []
        for raw, prefix in ((old, "a/"), (new, "b/")):
            if raw != "/dev/null":
                name = raw.removeprefix(prefix)
                check_path(name)
                names.append(name)
        if len(set(names)) != 1:
            raise ValueError("Expected one file path per patch; renames are unsupported")
        path = names[0]
        if git_header is not None and git_header != f"a/{path} b/{path}":
            raise ValueError("Conflicting Git and unified diff paths")
        if path not in scope or path in result:
            raise ValueError(f"Unselected or duplicate patch target: {path!r}")
        i += 2
        start = i
        if i >= len(lines) or not _HUNK.fullmatch(lines[i]):
            raise ValueError(f"Expected a unified diff hunk for {path!r}")
        old_remaining = new_remaining = 0
        while i < len(lines):
            line = lines[i]
            if not line or line.startswith(("diff --git ", "a/")):
                break
            if (line.startswith("--- ") and i + 1 < len(lines) and lines[i + 1].startswith("+++ ")
                    and not (old_remaining > 0 and new_remaining > 0)):
                break
            header = _HUNK.fullmatch(line)
            if header:
                if old_remaining or new_remaining or not header[1]:
                    index = ""
                old_remaining = int(header[2] or 1) if header[1] else 0
                new_remaining = int(header[3] or 1) if header[1] else 0
            elif line[0] in " +-":
                if line[0] in " -":
                    old_remaining -= 1
                if line[0] in " +":
                    new_remaining -= 1
            elif line != "\\ No newline at end of file":
                raise ValueError(f"Unsupported diff line for {path!r}")
            i += 1
        body = "\n".join(lines[start:i]) + "\n"
        if not any(line.startswith(("+", "-")) for line in lines[start:i]):
            raise ValueError(f"No text change in patch for {path!r}")
        if old_remaining or new_remaining or create or delete:
            index = ""
        result[path] = Patch(path, create, delete, body, index=index)
    if not result:
        raise ValueError("No file patches in diff")
    result[path].last = not fenced
    return result


def model_options():
    key = os.environ.get("PATCHLING_LLM_API_KEY", "").strip()
    if not key:
        raise ValueError("This operation requires PATCHLING_LLM_API_KEY in the server environment")
    return {"api_key": key, "base_url": os.environ.get("PATCHLING_LLM_BASE_URL")}


def check_provider_access(status):
    if status in (401, 402, 403):
        action = "Check the account balance." if status == 402 else "Check the server key and model access."
        raise ValueError(f"The provider rejected this request (HTTP {status}). {action}") from None


def call_provider(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except IncompleteCompletionError:
        raise ValueError("The model reply was incomplete. Check the output limit or try a smaller edit.") from None
    except Exception as exc:  # noqa: BLE001
        # Provider exceptions may contain echoed inputs or authorization headers.
        status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
        check_provider_access(status)
        raise ValueError("Patchling provider request failed. Check the server endpoint and model.") from None


def placed_by_number(body, text):
    """Whether only its line number places an insertion. Without context nothing in the file confirms it."""
    hunks = re.split(r"^@@.*\n", body, flags=re.M)[1:]
    return bool(text) and not all(re.search(r"^[ -]", hunk, re.M) for hunk in hunks)


def whole(patch, text):
    """Create or delete a file. The patch has to spell out all of its text."""
    try:
        files = apply_anchored(patch.diff(), {} if patch.create else {"file": text})
    except ValueError:
        raise ValueError(f"Creation or deletion hunk does not match: {patch.path!r}") from None
    return files.get("file")


def anchored(patch, text, fenced=True):
    """Return the text and how it matched if every hunk fits or is in place, or the first unresolved hunk."""
    try:
        plan = plan_anchored(patch.diff(fenced), {"file": text})
    except ValueError as exc:
        # A miscounted hunk can swallow the next file, which then is missing.
        code = getattr(exc, "code", None)
        code = code if code in ("no_match", "ambiguous") else "invalid_patch"
        return None, None, LocalMismatch(patch.path, code, getattr(exc, "reason", None))
    row = next((hunk for hunk in plan.hunks if hunk["reason"]), None)
    if row is None:
        updated = plan.files["file"]
        methods = {hunk["method"] for hunk in plan.hunks}
        method = "exact" if methods == {"exact"} else "satisfied" if updated == text else "anchored"
        return updated, method, None
    code = "ambiguous" if row["reason"] == "ambiguous_match" else "no_match"
    return None, None, LocalMismatch(patch.path, code, row["reason"], row.get("source_line"))


def cut_off(patch, text, mismatch):
    """The mismatch if the diff stops inside this patch, which a closed fence would rule out."""
    def malformed(found):
        return found is not None and found.details["reason"] == "malformed_hunk"

    unfenced = anchored(patch, text, fenced=False)[2] if patch.last else None
    return unfenced if malformed(unfenced) and not malformed(mismatch) else None


def adapted(patch, text):
    """Return the new text if only some context or names differ, or None."""
    try:
        match = core._try_local_apply(patch.path, text, patch.body)
    except SmartApplyError as exc:
        # The added lines may already be there, for example. A model cannot tell either.
        reason = "ambiguous_match" if exc.code == "ambiguous" else None
        raise LocalMismatch(patch.path, exc.code, reason) from None
    return match and match[1]


def apply_one(patch, original, local_only=False):
    """Return the new text, or None for a deletion, and how the patch matched."""
    if patch.create != (original is None):
        raise ValueError(f"File existence does not match patch header: {patch.path!r}")
    if original is not None and "\x00" in original:
        raise ValueError("Binary files are unsupported")
    crlf = original and "\r" not in patch.body and "\r\n" in original and "\n" not in original.replace("\r\n", "")
    text = original.replace("\r\n", "\n") if crlf else original
    method = "line_number" if placed_by_number(patch.body, text) else "exact"
    if patch.create or patch.delete:
        updated = whole(patch, text)
    else:
        planned, found, mismatch = anchored(patch, text)
        if cut := cut_off(patch, text, mismatch):
            raise cut
        updated = planned if found == "exact" else apply_patch_to_content(text, patch.body)
        if updated is None and "\r" in text:
            raise ValueError(f"Fuzzy apply requires consistent line endings: {patch.path!r}")
        if updated is None:
            updated, method = planned, found
        if updated is None:
            method = "adapted"
            updated = adapted(patch, text)
        if updated is None:
            if local_only:
                raise mismatch
            method = "model"
            try:
                options = model_options()
            except ValueError as exc:
                raise ValueError(f"{mismatch}. Correct the patch or allow a model repair. {exc}") from None
            model = (
                os.getenv("PATCHLING_SMARTAPPLY_MODEL")
                or os.getenv("PATCHLING_MODEL")
                or DEFAULT_MODEL
            )
            raw = call_provider(
                core.call_llm_for_apply_with_think_tool_available,
                patch.path,
                text,
                patch.body,
                model,
                preserve_whitespace=True,
                **options,
            )
            updated = core.strip_bad_output(raw, text)
            # Only modifications reach the provider. A literal deletion marker
            # in a hunk must not disable the library's collapse check.
            size_check_patch = None if "+++ /dev/null" in patch.body else patch.body
            if output_collapsed(text, updated, size_check_patch) or not llm_output_respects_diff(
                text, updated, patch.body
            ):
                raise SmartApplyError(f"Model output did not preserve the diff for {patch.path!r}")
    if crlf and updated is not None:
        updated = updated.replace("\n", "\r\n")
    return updated, method


def plan(diff, files, local_only=False):
    patches = parse(diff, files)
    changes = {}
    methods = {}
    for path, patch in patches.items():
        updated, methods[path] = apply_one(patch, files[path], local_only)
        if updated != files[path]:
            changes[path] = updated
    return changes, methods
