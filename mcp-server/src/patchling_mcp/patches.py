"""Validate every destination before applying unified text diffs in isolation."""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from patchling import DEFAULT_MODEL, IncompleteCompletionError, SmartApplyError, core, plan_anchored
from patchling.applydiff import (
    apply_changes_only,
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
    # carried by a hunk line is part of that file and must reach git apply.
    if not re.search(r"^(?:diff --git |--- |@@)[^\r\n]*\n", diff, re.M):
        diff = diff.replace("\r\n", "\n")
    lines = diff.strip("\n").split("\n")
    if lines[0] == "```diff" and lines[-1] == "```":
        lines = lines[1:-1]
    result = {}
    i = 0
    while i < len(lines):
        if not lines[i]:
            i += 1
            continue
        git_header = None
        if lines[i].startswith(("diff --git ", "a/")):
            git_header = lines[i].removeprefix("diff --git ")
            i += 1
            while i < len(lines) and _METADATA.fullmatch(lines[i]):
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
        result[path] = Patch(path, create, delete, body)
    if not result:
        raise ValueError("No file patches in diff")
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


def suits_git(body, original):
    """Git drops a hunk without line numbers after a numbered one, and moves an insertion past the end."""
    rows = body.split("\n")
    starts = [i for i, row in enumerate(rows) if row.startswith("@@")]
    count = (original or "").count("\n") + 1  # An insertion can name the line after the last.
    for start, end in zip(starts, [*starts[1:], len(rows)], strict=True):
        header = _HUNK.fullmatch(rows[start])
        if not header or header[1] is None:
            return False
        if int(header[1]) > count and not any(row.startswith((" ", "-")) for row in rows[start + 1:end]):
            return False
    return True


def standard(patch, original):
    """Git only sees a synthetic basename in a private scratch directory."""
    if not suits_git(patch.body, original):
        return False, None
    with tempfile.TemporaryDirectory(prefix="patchling-mcp-") as tmp:
        target = Path(tmp, "file")
        if original is not None:
            target.write_bytes(original.encode("utf-8"))
        old = "/dev/null" if patch.create else "a/file"
        new = "/dev/null" if patch.delete else "b/file"
        diff = f"--- {old}\n+++ {new}\n{patch.body}"
        result = subprocess.run(
            [
                "git",
                "apply",
                "--no-index",
                "--unidiff-zero",
                "--recount",
                "--whitespace=nowarn",
                "-",
            ],
            cwd=tmp,
            check=False,
            input=diff.encode(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={
                "PATH": os.defpath,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CEILING_DIRECTORIES": str(target.parent.parent),
            },
            timeout=30,
        )
        if result.returncode:
            return False, None
        return True, target.read_bytes().decode("utf-8") if target.exists() else None


def anchored(patch, text):
    """Return the text if every hunk matches or is already applied, or the first unresolved hunk."""
    try:
        plan = plan_anchored(f"--- a/file\n+++ b/file\n{patch.body}", {"file": text})
    except ValueError as exc:
        return None, LocalMismatch(patch.path, getattr(exc, "code", "invalid_patch"))
    row = next((hunk for hunk in plan.hunks if hunk["reason"]), None)
    if row is None:
        return plan.files["file"], None
    code = "ambiguous" if row["reason"] == "ambiguous_match" else "no_match"
    return None, LocalMismatch(patch.path, code, row["reason"], row.get("source_line"))


def apply_one(patch, original, local_only=False):
    """Return the new text, or None for a deletion, and how the patch matched."""
    if patch.create != (original is None):
        raise ValueError(f"File existence does not match patch header: {patch.path!r}")
    if original is not None and "\x00" in original:
        raise ValueError("Binary files are unsupported")
    crlf = original and "\r" not in patch.body and "\r\n" in original and "\n" not in original.replace("\r\n", "")
    text = original.replace("\r\n", "\n") if crlf else original
    method = "exact"
    ok, updated = standard(patch, text)
    if not ok:
        if text is not None and "\r" in text:
            raise ValueError(f"Fuzzy apply requires consistent line endings: {patch.path!r}")
        if patch.create or patch.delete:
            raise ValueError(f"Creation or deletion hunk does not match: {patch.path!r}")
        updated = apply_patch_to_content(text, patch.body)
        if updated is None:
            method = "adapted"
            updated = apply_changes_only(text, patch.body)
        if updated is None:
            updated, mismatch = anchored(patch, text)
            method = "satisfied" if updated == text else "anchored"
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
