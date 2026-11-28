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

    def encode(self, text, *args, **kwargs):
        return [0] * len(text or "")


@pytest.fixture
def fake_tiktoken(monkeypatch):
    """Stub tiktoken.get_encoding so a test needs no network or warm cache.

    On a cold cache, tiktoken.get_encoding("o200k_base") downloads the BPE file
    from openaipublic.blob.core.windows.net. patchling.core calls it in
    call_llm_for_diff and main(). Token counts are only used for logging and
    the large-prompt warning, so the exact counts do not matter in tests.
    """
    monkeypatch.setattr("patchling.core.tiktoken.get_encoding", lambda name: FakeEncoding())
    return FakeEncoding
