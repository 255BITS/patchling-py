"""Bounded generate, apply, and verify loop over an in-memory file map."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from ._lazy import bind_exports
from .core import SmartApplyError, build_environment, generate_diff, smartapply


@dataclass
class TransformRound:
    round: int
    diff: str
    error: str | None


@dataclass
class TransformResult:
    files: dict[str, str]
    verified: bool
    log: list[TransformRound]


def transform(
    files: Mapping[str, str],
    goal: str,
    *,
    verify: Callable[[dict[str, str]], bool | str | None],
    max_rounds: int = 3,
    generate: dict[str, Any] | None = None,
    apply: dict[str, Any] | None = None,
) -> TransformResult:
    """Try up to max_rounds diffs, starting each from the latest applied files.

    The synchronous verifier gets a snapshot. Return True or None to pass,
    False or a diagnostic string to fail, or raise with a diagnostic. The
    next prompt includes the original goal and the last failure. A refused
    smartapply is retried from the last applied files. Provider errors propagate.
    generate and apply pass keyword options to generate_diff and smartapply.
    """
    if not callable(verify):
        raise TypeError("verify must be callable")
    if type(max_rounds) is not int or max_rounds < 1:
        raise ValueError("max_rounds must be a positive integer")

    current = dict(files)
    prompt = goal
    log = []
    for round_number in range(1, max_rounds + 1):
        diff = generate_diff(build_environment(current), prompt, **(generate or {}))
        error = None
        try:
            current = smartapply(diff, current, **(apply or {}))
        except SmartApplyError as exc:
            error = f"SmartApplyError: {exc}"
        else:
            error = _verification_error(verify, current)

        log.append(TransformRound(round_number, diff, error))
        if error is None:
            return TransformResult(current, True, log)
        prompt = f"{goal}\n\nPrevious round failed:\n{error}"
    return TransformResult(current, False, log)


def _verification_error(verify, files):
    try:
        verdict = verify(files.copy())
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"
    if verdict is None or verdict is True:
        return None
    if verdict is False or isinstance(verdict, str):
        return verdict or "Verification failed"
    raise TypeError("verify must return True, False, a diagnostic string, or None")


bind_exports(__name__)
