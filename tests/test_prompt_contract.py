import hashlib
import json
from importlib.resources import files
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from patchling import core, filter_relevant

PARITY = Path(__file__).parent / "fixtures" / "parity"
FIXTURE = json.loads((PARITY / "prompt-requests.json").read_text(encoding="utf-8"))
RELEVANCE = json.loads((PARITY / "relevance.json").read_text(encoding="utf-8"))
PROMPT_BYTES = files("patchling").joinpath("parity").joinpath("prompts.json").read_bytes()
PROMPTS = json.loads(PROMPT_BYTES)


def test_packaged_prompts_match_shared_python_js_fixture_digest():
    assert hashlib.sha256(PROMPT_BYTES).hexdigest() == FIXTURE["contractSha256"]


@pytest.mark.parametrize("model", FIXTURE["models"], ids=lambda m: m["id"])
def test_diff_apply_and_relevance_send_shared_prompt_contract(model, monkeypatch, fake_tiktoken):
    requests = []

    def complete(**kwargs):
        requests.append(kwargs["messages"])
        message = SimpleNamespace(content="yes")
        return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None)

    monkeypatch.setattr(core, "call_llm", complete)
    client = Mock()
    client.return_value.chat.completions.create.side_effect = complete
    monkeypatch.setattr(core, "OpenAI", client)
    opts = {"model": model["id"], "api_key": "test-key"}
    images = [{"media_type": "image/png", "data": "YQ=="}]
    core.call_llm_for_diff("instructions", "change π", "File: a.txt\nold", images=images, **opts)
    core.call_llm_for_apply("a.txt", "old", "-old\n+new", extra_prompt="keep π", **opts)
    filter_relevant({"a.txt": "old"}, "change π", cache=False, call_llm=complete, **opts)

    def expected(system, user, image=False):
        text = system + "\n" + user if model["repeat"] else user
        content = text
        if image:
            content = [
                {"type": "text", "text": text},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}},
            ]
        return [{"role": "system", "content": system}, {"role": "user", "content": content}]

    apply_user = FIXTURE["applyUser"] + "\n\n" + PROMPTS["applyReminder"] + "\n\nkeep π"
    assert requests == [
        expected("instructions\n" + PROMPTS["diffToolPrompt"], FIXTURE["diffUser"], image=True),
        expected(PROMPTS["applySystemPrompt"], apply_user),
        expected(RELEVANCE["systemPrompt"], FIXTURE["filterUser"]),
    ]
