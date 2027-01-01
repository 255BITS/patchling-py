"""Only requests to the built-in transport require credentials."""

import asyncio
import sys

import pytest

from patchling import core, filter_relevant, gptpatch

FILES = {"one.py": "print('old')\n"}
PATCH = '--- a/one.py\n+++ b/one.py\n@@ -1 +1 @@\n-print("old")\n+print("new")\n'


@pytest.fixture(autouse=True)
def block_sdk(monkeypatch):
    def fail(*a, **kw):
        pytest.fail("unexpected SDK client")

    monkeypatch.setenv("OPENAI_API_KEY", "unrelated")
    monkeypatch.setattr(core, "OpenAI", fail)
    monkeypatch.setattr(core, "AsyncOpenAI", fail)


@pytest.mark.parametrize("key", [None, "", "  "])
def test_missing_or_cleared_key_never_falls_back_to_another_account(key, monkeypatch, fake_tiktoken):
    if key is not None:
        monkeypatch.setenv("PATCHLING_LLM_API_KEY", "previous-account")
    with pytest.raises(ValueError, match="PATCHLING_LLM_API_KEY"):
        core.generate_diff("", "change", api_key=key)
    with pytest.raises(ValueError, match="PATCHLING_LLM_API_KEY"):
        asyncio.run(core.agenerate_diff("", "change", api_key=key))
    with pytest.raises(ValueError, match="PATCHLING_LLM_API_KEY"):
        core.smartapply(PATCH, FILES, api_key=key)
    with pytest.raises(ValueError, match="PATCHLING_LLM_API_KEY"):
        asyncio.run(core.asmartapply(PATCH, FILES, api_key=key))
    with pytest.raises(RuntimeError, match="PATCHLING_LLM_API_KEY"):
        filter_relevant(FILES, "edit", api_key=key, cache=False)
    exact = PATCH.replace('"old"', "'old'")
    assert core.smartapply(exact, FILES, api_key=key) == {"one.py": 'print("new")\n'}
    assert asyncio.run(core.asmartapply(exact, FILES, api_key=key)) == {"one.py": 'print("new")\n'}


def test_apply_cli_suggests_local_retry(tmp_path, monkeypatch, capsys, fake_tiktoken):
    target = tmp_path / "one.py"
    target.write_text(FILES["one.py"])
    monkeypatch.setattr(sys, "argv", ["patchling-apply", "--diff", PATCH, "--repair", "--nobeep",
                                     "--project-dir", str(tmp_path)])
    assert gptpatch.main() == 1
    out = capsys.readouterr().out
    assert "--local-only" in out and "PATCHLING_SMARTAPPLY_API_KEY" in out
    assert target.read_text() == FILES["one.py"]


@pytest.mark.parametrize("url,expected", [
    ("https://API.ANTHROPIC.COM/v1", True),
    ("https://api.anthropic.com:443", True),
    ("https://compatible.test/api.anthropic.com/v1", False),
    ("https://api.anthropic.com.example.test", False),
])
def test_direct_provider_detection_uses_the_configured_origin(url, expected):
    assert core._uses_anthropic_messages(url) is expected
