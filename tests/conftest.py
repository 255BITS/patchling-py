import os

import pytest

_CONFIG_PREFIXES = ("PATCHLING_", "GPTDIFF_")


@pytest.fixture(autouse=True)
def _scrub_config_env(monkeypatch):
    """Keep tests hermetic against ambient patchling configuration.

    Patchling is configured entirely through ``PATCHLING_*`` environment
    variables (with ``GPTDIFF_*`` legacy aliases), so a value present on
    the host — for example a CI secret exported under the legacy name —
    must not leak into tests that assume a variable is unset. Tests that
    need a variable set it explicitly with ``monkeypatch.setenv``.
    """
    for name in list(os.environ):
        if name.startswith(_CONFIG_PREFIXES):
            monkeypatch.delenv(name, raising=False)


class FakeEncoding:
    """Stand-in for a tiktoken Encoding. One token per character."""

    def encode_ordinary(self, text):
        return [0] * len(text or "")


@pytest.fixture
def fake_tiktoken(monkeypatch):
    """Provide a local encoder even when the optional tokens extra is absent."""
    monkeypatch.setattr("patchling.core._get_token_encoding", FakeEncoding)
