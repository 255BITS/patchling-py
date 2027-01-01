"""Only requests to the built-in transport require credentials."""

import asyncio
import sys

import pytest

from patchling import afilter_relevant, core, filter_relevant, gptpatch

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


@pytest.mark.parametrize("key", [None, "", "mine"])
def test_a_client_of_the_caller_gets_a_key_only_if_the_caller_passes_one(key, monkeypatch, fake_tiktoken):
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "from the environment")
    keys = []

    def client(**request):
        keys.append(request["api_key"])
        assert "from the environment" not in str(request)
        return {"choices": [{"message": {"content": "yes"}, "finish_reason": "stop"}]}

    async def aclient(**request):
        return client(**request)

    core.generate_diff("", "change", api_key=key, call_llm=client)
    asyncio.run(core.agenerate_diff("", "change", api_key=key, call_llm=aclient))
    if key != "":
        filter_relevant(FILES, "edit", api_key=key, cache=False, call_llm=client)
        asyncio.run(afilter_relevant(FILES, "edit", api_key=key, cache=False, call_llm=aclient))
    assert keys == [key] * (2 if key == "" else 4)


def test_a_wrapper_around_the_built_in_client_still_finds_the_key(monkeypatch, fake_tiktoken):
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "from the environment")
    keys = []

    class Opened(Exception):
        pass

    def open_client(*, api_key, **options):
        keys.append(api_key)
        raise Opened

    monkeypatch.setattr(core, "OpenAI", open_client)
    for client in (core.call_llm, lambda **request: core.call_llm(**request)):
        with pytest.raises(Opened):
            core.generate_diff("", "change", call_llm=client)
        with pytest.raises(ValueError, match="PATCHLING_LLM_API_KEY"):
            core.generate_diff("", "change", api_key="", call_llm=client)
    assert keys == ["from the environment"] * 2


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
