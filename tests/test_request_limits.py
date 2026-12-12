from threading import Barrier, Lock
from time import sleep
from types import SimpleNamespace

import pytest

from patchling import filter_relevant, generate_diff, smartapply, smartapply_detailed
from patchling import core


def fuzzy_diff(paths):
    return "".join(
        f"--- a/{path}\n+++ b/{path}\n@@ -1,2 +1,2 @@\n"
        ' def greet():\n-    print("old")\n+    print("new")\n'
        for path in paths
    )


ORIGINAL = "def greet():\n    print('old')\n"
UPDATED = 'def greet():\n    print("new")\n'


@pytest.mark.parametrize("options, limit", [({}, 8), ({"concurrency": 3}, 3), ({"concurrency": 1}, 1)])
def test_smartapply_bounds_sixty_model_calls(monkeypatch, options, limit):
    files = {f"file{i}.py": ORIGINAL for i in range(60)}
    first_wave = Barrier(limit, timeout=5)
    lock = Lock()
    seen = set()
    active = peak = 0

    def apply(path, original, patch, model, **kwargs):
        nonlocal active, peak
        with lock:
            seen.add(path)
            active += 1
            peak = max(peak, active)
            wait = len(seen) <= limit
        try:
            if wait:
                first_wave.wait()
            sleep(0.01)  # Keep requests in flight while other files are scheduled.
            return UPDATED
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(core, "call_llm_for_apply_with_think_tool_available", apply)
    assert smartapply(fuzzy_diff(files), files, **options) == dict.fromkeys(files, UPDATED)
    assert peak == limit
    assert seen == files.keys()
    assert all(text == ORIGINAL for text in files.values())


@pytest.mark.parametrize("status", [401, 402, 403, 400])
def test_repair_after_provider_refusal(monkeypatch, status):
    sent = []
    error = RuntimeError("provider refusal")
    error.status_code = status

    def fail(path, *args, **kwargs):
        sent.append(path)
        raise error

    files = {"a": ORIGINAL, "b": ORIGINAL, "c": "old\n"}
    diff = fuzzy_diff(["a", "b"]) + "--- a/c\n+++ b/c\n@@ -1 +1 @@\n-old\n+new\n"
    monkeypatch.setattr(core, "call_llm_for_apply_with_think_tool_available", fail)
    with pytest.raises(RuntimeError) as result:
        smartapply(diff, files, concurrency=1)
    assert result.value is error
    assert sent == ["a"]
    sent.clear()
    detail = smartapply_detailed(diff, files, concurrency=1)
    assert sent == (["a", "b"] if status == 400 else ["a"])
    assert detail.files == {**files, "c": "new\n"}
    assert [item.status for item in detail.results] == ["failed", "failed", "clean"]
    if status != 400:
        assert f"HTTP {status}" in detail.results[1].error


@pytest.mark.parametrize("concurrency", [0, -1, 1.5, True])
def test_smartapply_requires_a_positive_worker_count(concurrency):
    with pytest.raises(ValueError, match="positive integer"):
        smartapply("", {}, concurrency=concurrency)


@pytest.mark.parametrize("timeout", [None, 0.25])
def test_public_apis_forward_provider_timeout(monkeypatch, fake_tiktoken, timeout):
    requests = []

    def create(**options):
        requests.append(options)
        content = next(outputs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])

    outputs = iter(["```diff\npatch\n```", UPDATED, "yes"])
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(core, "OpenAI", lambda **kwargs: client)
    options = {"api_key": "test"}
    if timeout is not None:
        options["timeout"] = timeout
    assert generate_diff("", "change", **options).strip() == "patch"
    files = {"greet.py": ORIGINAL}
    assert smartapply(fuzzy_diff(files), files, max_tokens=256, **options) == {"greet.py": UPDATED}
    assert filter_relevant(files, "find", **options).files == files
    assert len(requests) == 3
    for request in requests:
        if timeout is None:
            assert "timeout" not in request
        else:
            assert request["timeout"] == timeout


def test_anthropic_timeout_reaches_transport_and_propagates(monkeypatch, fake_tiktoken):
    failure = TimeoutError("read timed out")

    def post(url, *, headers, json, timeout):
        assert timeout == 0.25
        raise failure

    monkeypatch.setattr(core.requests, "post", post)
    with pytest.raises(TimeoutError) as caught:
        generate_diff("", "change", api_key="test", base_url="https://api.anthropic.com", timeout=0.25)
    assert caught.value is failure
