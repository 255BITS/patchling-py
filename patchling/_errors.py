"""The machine-readable refusals shared by every local applier."""

from __future__ import annotations


class PatchError(ValueError):
    """A patch was refused. Nothing was changed.

    `code` is stable across the JavaScript, Python and Rust packages. It is one
    of invalid_patch, unsafe_path, missing_file, already_exists,
    incomplete_deletion, no_match or ambiguous. The message text can change.
    `path` names the affected file when it is known. `reason`, `section` and
    `hunk` identify the first unresolved hunk of an anchored plan.
    """

    def __init__(self, message: str = "", code: str = "invalid_patch", path: str | None = None,
                 reason: str | None = None, section: int | None = None, hunk: int | None = None):
        super().__init__(message)
        self.code = code
        self.path = path
        self.reason = reason
        self.section = section
        self.hunk = hunk


class UnsafePathError(PatchError):
    """Raised when a diff/file path would resolve outside the project root."""

    def __init__(self, message: str = "", path: str | None = None):
        super().__init__(message, "unsafe_path", path)
