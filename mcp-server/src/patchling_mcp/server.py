"""Patchling tools for a local MCP client."""

from __future__ import annotations

import argparse
import os
from contextlib import redirect_stdout
from pathlib import Path
from threading import Lock
from typing import Any

import anyio
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

import patchling

from .patches import LocalMismatch, call_provider, check_provider_access, model_options, plan
from .workspace import MAX_BYTES, check_scope, commit, open_root, snapshot


def create_server(root_fd):
    server = FastMCP("patchling")
    lock = Lock()

    async def run(fn, *args):
        # The stdio transport owns its output stream before any tool is called.
        # Suppress the library's progress prints without retaining prompt content.
        def call():
            with lock, open(os.devnull, "w") as sink, redirect_stdout(sink):
                return fn(*args)

        return await anyio.to_thread.run_sync(call)

    def edit(diff, paths, files, goal=None, local_only=False):
        if (paths is None) == (files is None):
            raise ValueError("Supply exactly one of paths or files")
        if paths is not None:
            originals = snapshot(root_fd, paths, allow_missing=True)
            files = {path: file.text for path, file in originals.items()}
        else:
            check_scope(files)
            if sum(len((text or "").encode("utf-8")) for text in files.values()) > MAX_BYTES:
                raise ValueError("Selected files exceed the size limit")
        if goal is not None:
            options = model_options()
            environment = patchling.build_environment(
                {p: t for p, t in files.items() if t is not None}
            )
            # Include explicitly authorized new names in the model context.
            goal = f"{goal}\n\nAllowed file paths: {list(files)!r}"
            diff = call_provider(
                patchling.generate_diff,
                environment,
                goal,
                model=os.getenv("PATCHLING_MODEL"),
                **options,
            )
            if not diff.strip():
                raise ValueError("The model returned no file patch. Check the goal and selected paths.")
        try:
            changes, methods = plan(diff, files, local_only)
        except LocalMismatch as exc:
            return {"changed": [], "error": exc.details}
        result = {"changed": list(changes), "methods": methods}
        if paths is None:
            result["files"] = {p: t for p, t in (files | changes).items() if t is not None}
        else:
            commit(root_fd, originals, changes)
        if goal is not None:
            result["diff"] = diff
        return result

    @server.tool(
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True)
    )
    async def apply_patch(
        diff: str,
        paths: list[str] | None = None,
        files: dict[str, str | None] | None = None,
        local_only: bool = False,
    ) -> dict[str, Any]:
        """Apply a unified diff to selected workspace paths OR return updated in-memory files.
        Use null for a new in-memory file. If a hunk does not match locally, the server sends the affected
        file and patch to its configured model. Set local_only to true to forbid that. A mismatch then
        changes nothing and returns an error with its code, path, reason and source_line. For each file in
        the patch, methods is exact, line_number (an insertion without context, so check its place), adapted
        (some context or names differed, so review the edit), anchored (some hunks were already in place),
        satisfied (already applied) or model.
        """
        return await run(edit, diff, paths, files, None, local_only)

    @server.tool(
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True)
    )
    async def generate_and_apply(goal: str, paths: list[str]) -> dict[str, Any]:
        """Send selected workspace files and goal to the configured model, then apply its scoped diff."""
        if not goal.strip():
            raise ValueError("Supply a non-empty goal")
        return await run(edit, None, paths, None, goal)

    def select(goal, paths):
        options = model_options()
        files = snapshot(root_fd, paths)
        result = call_provider(
            patchling.filter_relevant,
            {path: file.text for path, file in files.items()},
            goal,
            model=os.getenv("PATCHLING_FILTER_MODEL"),
            **options,
        )
        # The published 0.9.6 client does not report a separate rejection status.
        check_provider_access(getattr(result, "rejected_status", None))
        if result.errors:
            raise ValueError("Relevance classification failed. Check the server key, balance and filter model.")
        return {"paths": list(result.files)}

    @server.tool(
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True)
    )
    async def filter_relevant(goal: str, paths: list[str]) -> dict[str, Any]:
        """Send selected workspace files to the configured relevance model and return matching paths."""
        if not goal.strip():
            raise ValueError("Supply a non-empty goal")
        return await run(select, goal, paths)

    return server


def main():
    parser = argparse.ArgumentParser(description="Run Patchling's scoped MCP server over stdio")
    parser.add_argument(
        "--root", type=Path, required=True, help="Absolute path of the authorized workspace"
    )
    args = parser.parse_args()
    try:
        fd = open_root(args.root)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    try:
        create_server(fd).run(transport="stdio")
    finally:
        os.close(fd)
