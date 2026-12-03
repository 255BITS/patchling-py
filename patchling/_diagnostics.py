"""Keep CLI output local to the command or its file worker."""

import logging
import sys
from contextlib import contextmanager
from contextvars import ContextVar

_cli_logger = ContextVar("patchling_cli_logger", default=None)


def diagnostic_logger(library_logger):
    return _cli_logger.get() or library_logger


@contextmanager
def cli_diagnostics(verbose):
    logger = logging.Logger("patchling.cli", logging.DEBUG if verbose else logging.INFO)
    logger.addHandler(logging.StreamHandler(sys.stdout))
    token = _cli_logger.set(logger)
    try:
        yield logger
    finally:
        _cli_logger.reset(token)
