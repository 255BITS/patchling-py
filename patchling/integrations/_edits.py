"""In-memory editing operations shared by the framework adapters."""

import json
from collections.abc import Mapping

from patchling import (
    IncompleteCompletionError,
    SmartApplyError,
    build_environment,
    generate_diff,
    parse_diff_per_file,
    smartapply,
)
from patchling.core import _MissingProviderKeyError
from patchling.relevance import _http_status


class _ProposalError(ValueError):
    """Fixed feedback for the agent. Never include file contents or provider messages."""


def tool_error_message(error: Exception) -> str:
    """Explain a failed tool call without forwarding a raw exception to a model."""
    if isinstance(error, _ProposalError):
        return str(error)
    if isinstance(error, _MissingProviderKeyError):
        return "No proposal. The host must configure PATCHLING_LLM_API_KEY before using a model."
    if isinstance(error, IncompleteCompletionError):
        return "The model reply was incomplete. Try a smaller edit or check the output limit."
    if isinstance(error, SmartApplyError):
        return "Patchling refused the edit. Check the target paths and context against the supplied snapshot."
    status = _http_status(error)
    if status in (401, 402, 403):
        action = "check the account balance" if status == 402 else "check the key and model access"
        return f"No proposal. The provider rejected the request (HTTP {status}). The host should {action}."
    return "No proposal. Check the tool arguments and the host's provider configuration before retrying."


class FileEdits:
    def __init__(self, files: Mapping[str, str]):
        self._files = dict(files)

    def patchling_edit_files(self, goal: str) -> str:
        """Propose edits to the supplied file snapshot from a natural-language goal."""
        if not goal.strip():
            raise _ProposalError("Supply a nonempty editing goal.")
        diff = generate_diff(build_environment(self._files), goal)
        return self._proposal(diff, generated=True)

    def patchling_apply_diff(self, diff: str) -> str:
        """Apply a unified diff in memory and return the diff and proposed changed files as JSON."""
        return self._proposal(diff, generated=False)

    def _proposal(self, diff: str, *, generated: bool) -> str:
        try:
            patches = parse_diff_per_file(diff)
        except ValueError as error:
            if generated:
                raise _ProposalError("The model produced an invalid patch. Check the goal and target paths.") from error
            raise _ProposalError("Check the unified diff headers, paths and file operations.") from error
        if not patches:
            if generated:
                raise _ProposalError("The model returned no file patch. Check the goal and supplied files.")
            raise _ProposalError("Supply a diff containing at least one file patch.")
        updated = smartapply(diff, self._files)
        changes = {
            path: updated.get(path)
            for path in self._files | updated
            if self._files.get(path) != updated.get(path)
        }
        return json.dumps({"diff": diff, "changes": changes}, ensure_ascii=False)
