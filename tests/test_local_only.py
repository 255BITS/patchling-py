"""`api_key=""` is the supported local mode of smartapply, even with a key configured."""

import asyncio

import pytest

from patchling import asmartapply, core, smartapply, smartapply_detailed

FILES = {"a.txt": "one\ntwo\nthree\n", "b.txt": "old\n"}
SLOPPY = "--- a/a.txt\n+++ b/a.txt\n@@ -70,9 +70,9 @@\n ONE\n-two\n+2\n three\n"
UNMATCHED = "--- a/b.txt\n+++ b/b.txt\n@@ -1 +1 @@\n-something else\n+new\n"
UPDATED = {"a.txt": "one\n2\nthree\n", "b.txt": "old\n"}


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "configured")
    monkeypatch.setattr(core, "_lazy", lambda name: lambda **options: pytest.fail("A client was created"))


def test_empty_key_recovers_sloppy_context_locally():
    files = dict(FILES)
    assert smartapply(SLOPPY, files, api_key="") == UPDATED
    assert asyncio.run(asmartapply(SLOPPY, files, api_key="")) == UPDATED
    assert files == FILES


def test_empty_key_raises_instead_of_calling_a_model():
    for call in (
        lambda: smartapply(SLOPPY + UNMATCHED, FILES, api_key=""),
        lambda: asyncio.run(asmartapply(SLOPPY + UNMATCHED, FILES, api_key="")),
    ):
        with pytest.raises(ValueError, match="PATCHLING_LLM_API_KEY"):
            call()
    result = smartapply_detailed(SLOPPY + UNMATCHED, FILES, api_key="")
    assert result.files == UPDATED
    assert [(r.path, r.status) for r in result.results] == [("a.txt", "adapted"), ("b.txt", "failed")]
