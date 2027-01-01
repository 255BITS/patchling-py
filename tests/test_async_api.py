"""Exercise the public coroutines with real SDK clients and in-memory HTTP."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import openai
import pytest

import patchling
from patchling import core


pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def completion(content):
    return httpx.Response(200, json={
        "id": "mock", "model": "test", "object": "chat.completion", "created": 1,
        "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6},
    })


@pytest.fixture
def transport(monkeypatch):
    """Inject only the HTTP transport, leaving SDK serialization and errors intact."""
    clients = []

    def install(handler):
        def client(**opts):
            http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            clients.append(http)
            return openai.AsyncOpenAI(http_client=http, **opts)
        monkeypatch.setattr(core, "AsyncOpenAI", client)
        return clients

    yield install
    assert all(client.is_closed for client in clients)


@pytest.mark.parametrize("model", ["test-model", "gemini-test"])
async def test_generate_and_apply_match_sync(model, transport, monkeypatch, fake_tiktoken, tmp_path):
    requests = []
    patch = (
        "First edit:\n```diff\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-old\n+new\n```\n"
        "Delete obsolete file:\n```diff\n--- a/obsolete\n+++ /dev/null\n@@ -1 +0,0 @@\n-gone\n```"
    )

    def respond(request):
        assert request.extensions["timeout"]["read"] == 1.25
        assert request.url == "https://mock.test/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer test-key"
        requests.append(json.loads(request.content))
        return completion(patch)

    clients = transport(respond)
    with httpx.Client(transport=httpx.MockTransport(respond)) as sync_http:
        monkeypatch.setattr(core, "OpenAI", lambda **opts: openai.OpenAI(http_client=sync_http, **opts))
        monkeypatch.setenv("PATCHLING_LLM_BASE_URL", "https://mock.test/v1")
        monkeypatch.setenv("PATCHLING_LLM_API_KEY", "test-key")
        picture = tmp_path / "diagram.png"
        picture.write_bytes(b"image")
        opts = dict(model=model, max_tokens=258, temperature=0.5, timeout=1.25, images=[str(picture)])
        files = {"a": "old\n", "obsolete": "gone\n", "keep": "as is\n"}
        environment = patchling.build_environment(files)
        diff = await patchling.agenerate_diff(environment, "update", **opts)
        assert diff == patchling.generate_diff(environment, "update", **opts)
    assert len(requests) == 2
    assert requests[0] == requests[1]
    assert requests[0]["messages"][1]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
    updated = await patchling.asmartapply(diff, files)
    assert updated == patchling.smartapply(diff, files) == {"a": "new\n", "keep": "as is\n"}
    assert len(clients) == 1
    assert files["a"] == "old\n" and "obsolete" in files


# The deletion uses double quotes while the original uses single quotes.
# The deterministic appliers hand this hunk to the model.
FUZZY = '--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,2 @@\n def f():\n-    print("old")\n+    print("new")\n'
ORIGINAL = {"app.py": "def f():\n    print('old')\n"}


@pytest.mark.parametrize(("wrapper", "leading", "ending", "suffix"), [
    ("", "", "\n", ""),
    ("", "", "  ", ""),
    ("<think>done</think>\n", "\n", "\n\n", ""),
    (" \n<think>done</think>\r\n", "\r\n", "  \r\n\r\n", ""),
    ("> Reasoning\nReasoned for 1 seconds\n", "", "  \n", ""),
    ("", "\n", "\n", "<think>unfinished"),
])
async def test_whole_file_repair_keeps_whitespace(
    wrapper, leading, ending, suffix, transport, monkeypatch, tmp_path, fake_tiktoken,
):
    # The quote mismatch requires a model. Whitespace around the unchanged
    # first line and the final newline belong to the file.
    before = leading + "  def f():\n    print('old')" + ending
    after = before.replace("old", "new")
    patch = FUZZY.replace(" def f():", "   def f():")
    reply = wrapper + after + suffix
    transport(lambda request: completion(reply))
    files = {"app.py": before}
    assert await patchling.asmartapply(patch, files, api_key="test") == {"app.py": after}
    monkeypatch.setattr(core, "call_llm_for_apply", lambda *_args, **_kwargs: reply)
    result = patchling.smartapply_detailed(patch, files)
    assert result.results[0].status == "llm"
    assert result.files == {"app.py": after}
    target = tmp_path / "app.py"
    target.write_bytes(before.encode())
    args = SimpleNamespace(beep=False, max_tokens=256, local_first=True)
    assert core.smart_apply_patch(tmp_path, patch, "", args).ok
    assert target.read_bytes() == after.encode()


@pytest.mark.parametrize("answer", ["<think>checking</think>\ndef f():\n    print('new')\n", ""])
async def test_model_rewrite_uses_same_validation(transport, answer, fake_tiktoken, monkeypatch, capsys):
    monkeypatch.setattr(core, "VERBOSE", True)

    def respond(request):
        body = json.loads(request.content)
        assert request.extensions["timeout"]["read"] == 0.75
        assert body["max_tokens"] == 310 and body["temperature"] == 0.0
        assert "app.py" in body["messages"][1]["content"]
        return completion(answer)

    transport(respond)
    opts = dict(api_key="test", max_tokens=310, timeout=0.75)
    if answer:
        updated = await patchling.asmartapply(FUZZY, ORIGINAL, **opts)
        assert updated["app.py"].splitlines() == ["def f():", "    print('new')"]
    else:
        with pytest.raises(patchling.SmartApplyError, match="empty or drastically shorter"):
            await patchling.asmartapply(FUZZY, ORIGINAL, **opts)
    assert capsys.readouterr().out == ""
    assert ORIGINAL["app.py"] == "def f():\n    print('old')\n"


async def test_model_error_propagates(transport, fake_tiktoken):
    transport(lambda request: httpx.Response(402, json={"error": {"message": "balance"}}))
    with pytest.raises(openai.APIStatusError) as err:
        await patchling.asmartapply(FUZZY, ORIGINAL, api_key="test")
    assert err.value.status_code == 402


async def test_filter_overlaps_requests_with_bound_and_preserves_order(transport):
    active = peak = 0
    overlap = asyncio.Event()

    async def respond(request):
        nonlocal active, peak
        active += 1
        assert request.extensions["timeout"]["read"] == 1.0
        peak = max(peak, active)
        if active == 2:
            overlap.set()
        await asyncio.wait_for(overlap.wait(), 3)
        await asyncio.sleep(0)
        active -= 1
        user = json.loads(request.content)["messages"][1]["content"]
        return completion("**no** unrelated" if "b.py" in user else "yes")

    clients = transport(respond)
    cache = patchling.RelevanceCache()
    files = {"a.py": "x", "b.py": "y", "c.py": "z", "yarn.lock": "ignored"}
    result = await patchling.afilter_relevant(files, "task", concurrency=2, api_key="test", cache=cache, timeout=1.0)
    assert peak == 2 and len(clients) == 1
    assert list(result.files) == ["a.py", "c.py"]
    assert [d.path for d in result.decisions] == list(files)
    assert result.billed_tokens == 18
    # Both entry points can reuse these decisions offline without credentials.
    for cached in (await patchling.afilter_relevant(files, "task", cache=cache),
                   patchling.filter_relevant(files, "task", cache=cache)):
        assert cached.files == result.files
        assert [d.cached for d in cached.decisions] == [True, True, True, False]
        assert cached.billed_tokens == 0
    assert len(clients) == 1


async def test_async_filter_effort_wire_format_and_sync_cache(transport):
    bodies = []

    def respond(request):
        bodies.append(json.loads(request.content))
        return completion("no" if "reasoning_effort" not in bodies[-1] else "yes")

    transport(respond)
    files = {"a": "body"}
    cache = patchling.RelevanceCache()
    options = [{"reasoning_effort": None}, {}, {"reasoning_effort": "high"}]
    for opts in options:
        result = await patchling.afilter_relevant(files, "task", api_key="test", cache=cache, **opts)
        assert not result.decisions[0].cached
    assert "reasoning_effort" not in bodies[0]
    assert [body["reasoning_effort"] for body in bodies[1:]] == ["none", "high"]
    for opts, expected in zip(options, [{}, files, files]):
        result = patchling.filter_relevant(files, "task", cache=cache, **opts)
        assert result.decisions[0].cached
        assert result.files == expected


async def test_native_anthropic_filter_omits_openai_effort_from_request_and_key(monkeypatch):
    async def respond(request):
        assert "reasoning_effort" not in json.loads(request.content)
        return httpx.Response(200, json={
            "content": [{"type": "text", "text": "no"}],
            "usage": {"input_tokens": 4, "output_tokens": 1},
        })

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(core.httpx, "AsyncClient", lambda **opts: client)
    cache = patchling.RelevanceCache()
    opts = dict(model="claude", base_url="https://api.anthropic.com", cache=cache)
    result = await patchling.afilter_relevant({"a": "body"}, "task", api_key="test", **opts)
    assert not result.files and not result.errors
    assert result.decisions[0].cache_key == cache.make_key("claude", "task", "body", "a", effort=None)
    assert patchling.filter_relevant({"a": "body"}, "task", **opts).decisions[0].cached


async def test_filter_retries_and_caches_the_effective_effort(transport):
    attempts = []
    sleeps = []
    cache = patchling.RelevanceCache()

    async def sleep(delay):
        sleeps.append(delay)

    def respond(request):
        attempts.append(json.loads(request.content).get("reasoning_effort"))
        if len(attempts) == 1:
            return httpx.Response(503, json={"error": {"message": "unavailable"}})
        if len(attempts) == 2:
            return httpx.Response(400, json={"error": {"message": "unsupported reasoning_effort"}})
        return completion("no")

    transport(respond)
    files = {"a": "body"}
    result = await patchling.afilter_relevant(files, "task", api_key="test", cache=cache, sleep=sleep)
    assert attempts == ["none", "none", None] and sleeps == [0.5]
    assert result.files == {}
    empty_effort_key = cache.make_key(result.model, "task", "body", "a", effort="")
    assert result.decisions[0].cache_key == empty_effort_key
    assert patchling.filter_relevant(files, "task", cache=cache).decisions[0].cached


async def test_malformed_filter_result_fails_open_and_is_retried(transport):
    answers = iter(["maybe", "no"])
    transport(lambda request: completion(next(answers)))
    opts = dict(api_key="test", cache=patchling.RelevanceCache())
    first = await patchling.afilter_relevant({"a": "body"}, "task", **opts)
    assert first.files == {"a": "body"} and first.decisions[0].failed_open
    second = await patchling.afilter_relevant({"a": "body"}, "task", **opts)
    assert not second.files and not second.decisions[0].cached


async def test_filter_cancellation_reaches_active_requests(transport):
    started = asyncio.Event()
    active = 0
    cancelled = 0

    async def respond(request):
        nonlocal active, cancelled
        active += 1
        if active == 2:
            started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled += 1
            raise

    transport(respond)
    task = asyncio.create_task(patchling.afilter_relevant(
        {"a": "a", "b": "b", "c": "c"}, "task", api_key="test", concurrency=2,
    ))
    try:
        await asyncio.wait_for(started.wait(), 3)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert active == cancelled == 2


async def test_native_anthropic_generation_uses_shared_format(monkeypatch, fake_tiktoken):
    seen = []
    async def respond(request):
        assert str(request.url) == "https://api.anthropic.com/v1/messages"
        assert request.headers["x-api-key"] == "test"
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={
            "content": [{"type": "text", "text": "```diff\nkept\n```"}],
            "usage": {"input_tokens": 4, "output_tokens": 2},
        })

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(core.httpx, "AsyncClient", lambda **opts: client)
    diff = await patchling.agenerate_diff(
        "File: a", "task", model="claude", api_key="test", base_url="https://api.anthropic.com",
        anthropic_budget_tokens=128, max_tokens=256,
    )
    assert diff == "kept\n" and client.is_closed
    assert seen[0]["thinking"] == {"budget_tokens": 128, "type": "enabled"}
    assert seen[0]["system"] and seen[0]["messages"] == [{"role": "user", "content": "task\nFile: a"}]


@pytest.mark.parametrize("finish_reason", ["stop", "length", None])
async def test_stream_and_usage_require_a_complete_diff(transport, finish_reason):
    tokens, usages = [], []
    body = "```diff\npartial diff\n```"
    attempts = []

    def respond(request):
        attempts.append(json.loads(request.content))
        if len(attempts) == 1:
            return httpx.Response(429, headers={"retry-after": "0"}, json={"error": {}})
        events = [{"choices": [{"delta": {"content": body}, "finish_reason": None}]}]
        if finish_reason:
            events.append({"choices": [{"delta": {}, "finish_reason": finish_reason}]})
        usage = {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}
        events.append({"choices": [], "usage": usage})
        sse = "".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=sse)

    transport(respond)
    opts = dict(on_token=tokens.append, on_usage=usages.append, api_key="test")
    if finish_reason == "stop":
        assert await patchling.agenerate_diff("files", "task", **opts) == "partial diff\n"
        assert usages == [{"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}]
    else:
        with pytest.raises(patchling.IncompleteCompletionError):
            await patchling.agenerate_diff("files", "task", **opts)
        assert usages == []
    assert tokens == [body]
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert "max_tokens" not in attempts[0]
    assert attempts[0]["stream_options"] == {"include_usage": True}


async def test_apply_concurrency_bounds_model_rewrites(transport):
    files = {f"{i}.py": ORIGINAL["app.py"] for i in range(5)}
    diff = "".join(FUZZY.replace("app.py", path) for path in files)
    overlap = asyncio.Event()
    active = peak = 0

    async def respond(request):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        if active == 2:
            overlap.set()
        await asyncio.wait_for(overlap.wait(), 3)
        await asyncio.sleep(0)
        active -= 1
        return completion("def f():\n    print('new')")

    transport(respond)
    updated = await patchling.asmartapply(diff, files, api_key="test", concurrency=2)
    assert updated == dict.fromkeys(files, "def f():\n    print('new')")
    assert peak == 2


async def test_injected_async_generation_and_legacy_prepend(tmp_path):
    instructions = tmp_path / "style"
    instructions.write_text("Keep comments.", encoding="utf-8")

    async def custom_model(**kwargs):
        assert kwargs["api_key"] == "test"
        assert kwargs["messages"][0]["content"].startswith("Keep comments.\n")
        return {"choices": [{"message": {"content": "```diff\nx\n```"}}]}

    with pytest.warns(DeprecationWarning, match="instruction text") as warning:
        diff = await patchling.agenerate_diff("files", "goal", api_key="test", prepend=str(instructions),
                                               call_llm=custom_model)
    assert diff == "x\n" and warning[0].filename == __file__


REWRITE_CASES = json.loads(
    (Path(__file__).parent / "fixtures" / "parity" / "smartapply-rewrite.json").read_text()
)["cases"]


@pytest.mark.parametrize("case", REWRITE_CASES, ids=lambda case: case["id"])
async def test_async_model_rewrites_use_the_parity_contract(case, transport, monkeypatch):
    monkeypatch.setattr(core, "_try_local_apply", lambda *args: None)
    calls = []

    def respond(request):
        calls.append(request)
        return completion(case["modelOutput"])

    transport(respond)
    files = dict(case["original"])
    if case["expected"] == "SmartApplyError":
        with pytest.raises(patchling.SmartApplyError):
            await patchling.asmartapply(case["diff"], files, api_key="test")
    else:
        updated = await patchling.asmartapply(case["diff"], files, api_key="test")
        assert updated == {"f.txt": case["modelOutput"]}
    assert len(calls) == 1
    assert files == case["original"]


@pytest.mark.parametrize("damage_padding", [False, True])
async def test_windowed_repair_preserves_context(transport, monkeypatch, damage_padding):
    lines = [f"property{i} = 0" for i in range(350)]
    lines[180:182] = ["[red]", "mode = 'old'"]
    original = "\r\n".join(lines) + "\r\n"
    patch = '--- a/settings.ini\n+++ b/settings.ini\n@@ -3,2 +3,2 @@\n [red]\n-mode = "old"\n+mode = "new"'
    region = "\r\n".join(lines[120:242]) + "\r\n"
    requests = []
    validations = []
    validate = core.llm_output_respects_diff

    def checked(old, new, diff):
        validations.append((old, new))
        return validate(old, new, diff)

    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        prompt = body["messages"][1]["content"]
        assert f"Excerpt:\n```\n{region}\n```" in prompt
        assert lines[0] not in prompt and lines[-1] not in prompt
        reply = region.replace("'old'", '"new"')
        if damage_padding:
            reply = reply.replace("property140", "other")
        return completion(reply.replace("\r\n", "\n"))

    transport(respond)
    monkeypatch.setattr(core, "llm_output_respects_diff", checked)
    files = {"settings.ini": original}
    if damage_padding:
        with pytest.raises(patchling.SmartApplyError, match="neighborhood"):
            await patchling.asmartapply(patch, files, api_key="test")
    else:
        result = await patchling.asmartapply(patch, files, api_key="test")
        expected = original.replace("'old'", '"new"')
        assert result == {"settings.ini": expected}
        assert validations == [(original, expected)]
    assert len(requests) == 1
    assert files == {"settings.ini": original}


@pytest.mark.parametrize("reason", ["length", "content_filter"])
async def test_incomplete_model_repair_preserves_original(transport, fake_tiktoken, reason):
    def respond(request):
        body = completion("def f():\n    print('new')\n").json()
        body["choices"][0]["finish_reason"] = reason
        return httpx.Response(200, json=body)

    transport(respond)
    files = ORIGINAL.copy()
    with pytest.raises(patchling.IncompleteCompletionError, match=reason):
        await patchling.asmartapply(FUZZY, files, api_key="test")
    assert files == ORIGINAL


async def test_async_repair_continues_from_prior_section(transport, fake_tiktoken):
    calls = []
    def respond(request):
        calls.append(json.loads(request.content)["messages"][1]["content"])
        return completion("def f():\n    print('new')\n")
    transport(respond)
    first = "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-def first():\n+def f():\n"
    last = "--- a/app.py\n+++ b/app.py\n@@ -2 +2 @@\n-    print('new')\n+    return 1\n"
    initial = {"app.py": "def first():\n    print('old')\n"}
    result = await patchling.asmartapply(first + FUZZY + last, initial, api_key="offline")
    assert result["app.py"] == "def f():\n    return 1\n"
    assert len(calls) == 1 and "def first():" not in calls[0]


@pytest.mark.parametrize("base_url,direct", [
    ("https://API.OPENAI.COM:443/v1", True),
    ("https://proxy.test/api.openai.com/v1", False),
    ("https://api.openai.com.example.test/v1", False),
])
async def test_gpt6_caps_and_sampling_match_across_transports(base_url, direct, transport, monkeypatch, fake_tiktoken):
    sent = []
    fixed = ORIGINAL["app.py"].replace("old", "new")

    def respond(request):
        sent.append(json.loads(request.content))
        return completion("```diff\n" + FUZZY + "```" if len(sent) <= 2 else fixed)

    transport(respond)
    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        monkeypatch.setattr(core, "OpenAI", lambda **opts: openai.OpenAI(http_client=http, **opts))
        options = dict(base_url=base_url, api_key="fixture", model="gpt-6.3-astra", max_tokens=4096)
        diff = patchling.generate_diff("files", "edit", **options)
        assert await patchling.agenerate_diff("files", "edit", **options) == diff
        assert patchling.smartapply(FUZZY, ORIGINAL, **options) == {"app.py": fixed}
        assert await patchling.asmartapply(FUZZY, ORIGINAL, **options) == {"app.py": fixed}
    assert len(sent) == 4
    assert sent[0] == sent[1] and sent[2] == sent[3]
    for i, body in enumerate(sent):
        if direct:
            assert body["max_completion_tokens"] == 4096
            assert "temperature" not in body and "max_tokens" not in body
        else:
            assert body["temperature"] == (1 if i < 2 else 0)
            assert body["max_tokens"] == 4096 and "max_completion_tokens" not in body


async def test_independent_generation_and_repair_effort(transport, monkeypatch, fake_tiktoken):
    sent = []
    fixed = ORIGINAL["app.py"].replace("old", "new")

    def respond(request):
        body = json.loads(request.content)
        sent.append((body["model"], body["reasoning_effort"]))
        assert "temperature" not in body and body["max_completion_tokens"] == 4096
        return completion(f"```diff\n{FUZZY}```" if body["model"] == "gpt-6.3-astra" else fixed)

    transport(respond)
    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        monkeypatch.setattr(core, "OpenAI", lambda **opts: openai.OpenAI(http_client=http, **opts))
        config = dict(base_url="https://api.openai.com/v1", api_key="fixture", max_tokens=4096)
        generate = dict(config, model="gpt-6.3-astra", reasoning_effort="xhigh")
        repair = dict(config, model="gpt-6-luna", reasoning_effort="none")
        assert patchling.generate_diff("files", "edit", **generate) == FUZZY
        assert await patchling.agenerate_diff("files", "edit", **generate) == FUZZY
        assert patchling.smartapply(FUZZY, ORIGINAL, **repair) == {"app.py": fixed}
        assert patchling.smartapply_detailed(FUZZY, ORIGINAL, **repair).files == {"app.py": fixed}
        assert await patchling.asmartapply(FUZZY, ORIGINAL, **repair) == {"app.py": fixed}
    assert sent == [("gpt-6.3-astra", "xhigh")] * 2 + [("gpt-6-luna", "none")] * 3


@pytest.mark.parametrize("anchored_context", [False, True])
async def test_edit_of_a_file_outside_the_map_makes_no_request(monkeypatch, anchored_context):
    monkeypatch.setattr(core, "AsyncOpenAI", lambda **options: pytest.fail("requested a model"))
    patch = "--- a/gone.py\n+++ b/gone.py\n@@ -1 +1 @@\n-a\n+b\n"
    with pytest.raises(patchling.SmartApplyError) as refused:
        await patchling.asmartapply(patch, {"here.py": "a\n"}, api_key="test", anchored_context=anchored_context)
    assert (refused.value.code, refused.value.path) == ("missing_file", "gone.py")
