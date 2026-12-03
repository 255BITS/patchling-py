"""In-memory editing operations shared by the framework adapters."""

import json
from collections.abc import Mapping

from patchling import build_environment, generate_diff, parse_diff_per_file, smartapply


class FileEdits:
    def __init__(self, files: Mapping[str, str]):
        self._files = dict(files)

    def patchling_edit_files(self, goal: str) -> str:
        """Propose edits to the supplied file snapshot from a natural-language goal."""
        if not goal.strip():
            raise ValueError("Supply a nonempty editing goal.")
        diff = generate_diff(build_environment(self._files), goal)
        return self.patchling_apply_diff(diff)

    def patchling_apply_diff(self, diff: str) -> str:
        """Apply a unified diff in memory and return the diff and proposed changed files as JSON."""
        patches = parse_diff_per_file(diff)
        if not patches:
            raise ValueError("Supply a diff containing at least one file patch.")
        updated = smartapply(diff, self._files)
        changes = {
            path: updated.get(path)
            for path, _ in patches
            if self._files.get(path) != updated.get(path)
        }
        return json.dumps({"diff": diff, "changes": changes}, ensure_ascii=False)
