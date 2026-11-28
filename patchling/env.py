"""Environment access shared by the library and the CLI.

Overrides registered with ``set_env`` are consulted before the process
environment, matching ``getEnv`` / ``setEnv`` in the JS package
(255BITS/patchling, ``src/env.js``).

Configuration variables carry the ``PATCHLING_`` prefix (for example
``PATCHLING_MODEL``). The historical ``GPTDIFF_`` spellings from the
project's gptdiff days remain as legacy aliases: when a ``PATCHLING_*``
variable is unset, its ``GPTDIFF_*`` spelling is consulted, and the
``PATCHLING_`` spelling always wins when both are set.
"""

from __future__ import annotations

import os

# Used by ``generate_diff`` and ``smartapply`` when ``PATCHLING_MODEL`` is unset.
# Same id as the JS package's DEFAULT_MODEL. The previous default,
# "deepseek-reasoner", is not listed on NanoGPT (the default base URL).
DEFAULT_MODEL: str = "deepseek/deepseek-v4.1-flash-1017"
DEFAULT_BASE_URL: str = "https://nano-gpt.com/api/v1/"

_PREFIX = "PATCHLING_"
_LEGACY_PREFIX = "GPTDIFF_"

_overrides: dict[str, str] = {}


def _candidate_names(name: str) -> list[str]:
    """Return the spellings to try for ``name``, most preferred first."""
    if name.startswith(_PREFIX):
        return [name, _LEGACY_PREFIX + name[len(_PREFIX) :]]
    if name.startswith(_LEGACY_PREFIX):
        return [_PREFIX + name[len(_LEGACY_PREFIX) :], name]
    return [name]


def set_env(name: str, value: str | None) -> None:
    """Register an environment override. Pass None to clear it."""
    if value is None:
        _overrides.pop(name, None)
    else:
        _overrides[name] = value


def get_env(name: str, fallback: str | None = None) -> str | None:
    """Read ``name`` from overrides, then the process environment, then ``fallback``.

    ``PATCHLING_*`` variables also resolve through their legacy
    ``GPTDIFF_*`` alias (and vice versa), with the ``PATCHLING_``
    spelling taking precedence.
    """
    names = _candidate_names(name)
    for candidate in names:
        if candidate in _overrides:
            return _overrides[candidate]
    for candidate in names:
        if candidate in os.environ:
            return os.environ[candidate]
    return fallback
