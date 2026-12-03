"""Compatibility import for applications migrating to patchling."""

import sys as _sys

from patchling import *  # noqa: F401,F403
from patchling import __all__ as __all__

print("gptdiff is deprecated. Use patchling instead (pip install patchling).", file=_sys.stderr)
