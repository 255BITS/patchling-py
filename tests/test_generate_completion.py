"""Diff generation through the public API, using a local HTTP fixture."""

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import logging
import re
import sys
from threading import Thread

import openai
import pytest
import requests

from patchling import IncompleteCompletionError, call_llm_for_diff, filter_relevant, generate_diff
from patchling import core


RAW = "> Reasoning\nReasoned for 2 seconds\n```diff\nexample diff\n```"
USAGE = {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5}


def answer(reason="stop"):
    return {"choices": [{"message": {"content": RAW}, "finish_reason": reason}], "usage": USAGE}


def stream(reason, parts=(RAW,)):
    events = [{"choices": [{"delta": {"content": part}, "finish_reason": None}]} for part in parts]
    events.extend([
        {"choices": [{"delta": {}, "finish_reason": reason}]},
        {"choices": [], "usage": USAGE},
    ])
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n"


@pytest.fixture
def endpoint(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    responses = []
    requests_seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            requests_seen.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            status, body, headers = responses.pop(0) if responses else (400, {}, {})
            is_sse = isinstance(body, str)
            self.send_response(status)
            self.send_header("Content-Type", "text/event-stream" if is_sse else "application/json")
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write((body if is_sse else json.dumps(body)).encode())

        def log_message(self, *_):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield dict(api_key="test", base_url=f"http://127.0.0.1:{server.server_port}"), responses, requests_seen
        finally:
            server.shutdown()
            thread.join()


def test_generation_retries_and_reports_usage(endpoint, monkeypatch, capsys):
    options, responses, seen = endpoint
    responses.extend([(429, {}, {"Retry-After": "0.25"}), (503, {}, {}), (200, answer(), {})])
    delays, usages = [], []
    monkeypatch.setattr(core._completion.time, "sleep", delays.append)
    assert generate_diff("files", "goal", on_usage=usages.append, **options) == "example diff\n"
    assert usages == [USAGE]
    assert delays == [0.25, 3.0]
    assert len(seen) == 3
    assert all(request == seen[0] for request in seen)
    assert "max_tokens" not in seen[0]
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(("status", "delays"), [(401, []), (502, [1.5, 3, 6])])
def test_permanent_or_exhausted_failure(endpoint, monkeypatch, status, delays):
    options, responses, seen = endpoint
    responses.extend([(status, {}, {})] * 4)
    sleeps = []
    monkeypatch.setattr(core._completion.time, "sleep", sleeps.append)
    with pytest.raises(openai.APIStatusError) as caught:
        generate_diff("files", "goal", **options)
    assert caught.value.status_code == status
    assert len(seen) == len(delays) + 1
    assert sleeps == delays


def test_relevance_retains_its_own_retry_budget(endpoint, monkeypatch):
    options, responses, seen = endpoint
    responses.extend([(429, {}, {})] * 8)
    delays = []
    monkeypatch.setattr(core._completion.time, "sleep", lambda _: pytest.fail("nested retry"))
    result = filter_relevant({"a.py": "x"}, "goal", cache=False, max_attempts=2,
                             sleep=delays.append, retry_backoff=0.1, **options)
    assert result.decisions[0].failed_open
    assert len(seen) == 2
    assert delays == [0.1]


@pytest.mark.parametrize("reason", ["length", "content_filter", "tool_calls", "cancelled", "error"])
@pytest.mark.parametrize("streaming", [False, True])
def test_partial_diff_is_never_returned(endpoint, reason, streaming):
    options, responses, seen = endpoint
    responses.append((200, stream(reason) if streaming else answer(reason), {}))
    tokens, usages = [], []
    with pytest.raises(IncompleteCompletionError, match=reason) as caught:
        generate_diff("files", "goal", on_token=tokens.append if streaming else None,
                      on_usage=usages.append, **options)
    # The stream closes immediately on failure, before its final usage event.
    assert caught.value.token_usage == ((0, 0, 0) if streaming else (2, 3, 5))
    assert len(seen) == 1
    assert usages == []
    assert tokens == ([RAW] if streaming else [])


def test_failed_stream_keeps_usage_already_received(endpoint):
    options, responses, _ = endpoint
    partial = {"choices": [{"delta": {"content": RAW}, "finish_reason": None}], "usage": USAGE}
    responses.append((200, f"data: {json.dumps(partial)}\n\ndata: [DONE]\n\n", {}))
    with pytest.raises(IncompleteCompletionError, match="terminal") as caught:
        generate_diff("files", "goal", on_token=lambda _: None, **options)
    assert caught.value.token_usage == (2, 3, 5)
    assert RAW not in str(caught.value)


def test_stream_assembles_raw_deltas_and_terminal_usage(endpoint):
    options, responses, seen = endpoint
    # Split the diff fence between deltas so extraction must use the joined text.
    responses.append((200, stream("stop", [RAW[:-2], RAW[-2:]]), {}))
    tokens, usages = [], []
    assert generate_diff("files", "goal", max_tokens=42, on_token=tokens.append,
                         on_usage=usages.append, **options) == "example diff\n"
    assert tokens == [RAW[:-2], "``"]
    assert usages == [USAGE]
    assert seen[0]["max_tokens"] == 42
    assert seen[0]["stream"] is True
    assert seen[0]["stream_options"] == {"include_usage": True}


def test_callback_failure_does_not_replay_stream(endpoint):
    options, responses, seen = endpoint
    responses.append((200, stream("stop"), {}))
    response = requests.Response()
    response.status_code = 503
    failure = requests.HTTPError(response=response)

    def reject_token(_):
        raise failure

    with pytest.raises(requests.HTTPError) as caught:
        generate_diff("files", "goal", on_token=reject_token, **options)
    assert caught.value is failure
    assert len(seen) == 1


def test_interrupted_stream_cannot_return_a_valid_diff_prefix(endpoint):
    options, responses, seen = endpoint
    responses.append((200, stream("stop").split("\n\n")[0] + "\n\n", {}))
    tokens = []
    with pytest.raises(IncompleteCompletionError, match="terminal"):
        generate_diff("files", "goal", on_token=tokens.append, **options)
    assert tokens == [RAW]
    assert len(seen) == 1


def test_injected_client_logs_and_preserves_lower_level_result(caplog, capsys, fake_tiktoken):
    tokens, usages = [], []

    def injected(**kwargs):
        assert kwargs["messages"][1]["content"] == "goal\nfiles"
        kwargs["on_token"](RAW)
        return answer()

    with caplog.at_level(logging.INFO, logger="patchling.core"):
        result = call_llm_for_diff("system", "goal", "files", "model", call_llm=injected,
                                   on_token=tokens.append, on_usage=usages.append)
    assert result == ("```diff\nexample diff\n```", "example diff\n", 2, 3, 5)
    assert tokens == [RAW]
    assert usages == [USAGE]
    assert capsys.readouterr().out == ""
    assert "Generation reply received" in caplog.text
    assert "Diff generated." not in caplog.text
    assert "Reasoned for" not in caplog.text


def test_injected_client_cannot_return_a_truncated_diff():
    with pytest.raises(IncompleteCompletionError, match="length"):
        generate_diff("files", "goal", call_llm=lambda **kwargs: answer("length"))


@pytest.mark.parametrize("model,repetitions", [("model", 1), ("google/gemini-pro", 2)])
def test_cli_preview_matches_request_text(monkeypatch, tmp_path, fake_tiktoken, capsys, model, repetitions):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "x.py").write_bytes(b"foo()\r\n")
    monkeypatch.setattr(core.shutil, "which", lambda _: None)
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "test")
    seen = []

    def injected(**kwargs):
        seen.append(kwargs["messages"])
        response = answer()
        diff = "--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-foo()\n+bar()\n"
        response["choices"][0]["message"]["content"] = RAW.replace("example diff\n", diff)
        return response

    monkeypatch.setattr(core, "call_llm", injected)
    args = ["patchling", "edit", "x.py", "--model", model, "--prepend", "Keep public names."]
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit) as done:
        core.main()
    assert done.value.code == 0 and not seen
    preview = (tmp_path / "prompt.txt").read_bytes().decode()
    assert "sample diff" in capsys.readouterr().out
    assert preview.count("Keep public names.") == repetitions
    assert preview.count(core.DIFF_TOOL_PROMPT) == repetitions
    monkeypatch.setattr(sys, "argv", args + ["--call"])
    assert core.main() == 0
    assert len(seen) == 1
    assert preview == "\n".join(message["content"] for message in seen[0])


@pytest.mark.parametrize("verbose", [False, True])
def test_cli_progress_and_default_limit(monkeypatch, tmp_path, capsys, fake_tiktoken, verbose):
    seen = []
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(core, "VERBOSE", False)
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "test")
    args = ["patchling", "goal", "--call", "--nobeep", "--model", "model"]
    monkeypatch.setattr(sys, "argv", args + (["--verbose"] if verbose else []))
    diff = "--- a/file.txt\n+++ b/file.txt\n@@ -1 +1 @@\n-before\n+after\n"
    raw = RAW.replace("example diff\n", diff)

    def injected(**kwargs):
        seen.append(kwargs)
        response = answer()
        response["choices"][0]["message"]["content"] = raw
        return response

    monkeypatch.setattr(core, "call_llm", injected)
    assert core.main() == 0
    assert (tmp_path / "diff.patch").read_bytes() == diff.encode()
    output = capsys.readouterr().out
    assert seen[0]["max_tokens"] == 30000
    assert re.search(r"Generation reply received in \d+s\.", output)
    assert ("Swallowed reasoning > Reasoning" in output) is verbose
    assert "reported 5 tokens for generation with model." in output
    if verbose:
        assert "Debug: Raw LLM Response\n---\n" + raw + "\n---" in output
        assert "\033[92mSYSTEM PROMPT\033[0m" in output
        assert "Reported input and output counts were 2 and 3." in output
    else:
        assert re.search(r"Requesting a diff from \033\[92mmodel\033\[0m .* with about \d+ text tokens\.\.\.", output)


def test_anthropic_required_limit_retry_and_truncation(monkeypatch, capsys):
    statuses = iter([(503, {}), (200, {"stop_reason": "max_tokens"})])
    requests_seen, delays = [], []

    def post(url, headers, json):
        requests_seen.append(json)
        status, payload = next(statuses)
        response = requests.Response()
        response.status_code = status
        response.json = lambda: payload
        return response

    monkeypatch.setattr(core.requests, "post", post)
    monkeypatch.setattr(core._completion.time, "sleep", delays.append)
    with pytest.raises(IncompleteCompletionError, match="max_tokens"):
        generate_diff("files", "goal", api_key="test", base_url="https://api.anthropic.com")
    assert [r["max_tokens"] for r in requests_seen] == [32000, 32000]
    assert delays == [1.5]
    assert capsys.readouterr().out == ""


def test_anthropic_text_blocks_and_terminal_reason():
    payload = {"content": [{"type": "text", "text": "first\n"}, {"type": "text", "text": "second"}],
               "usage": {"input_tokens": 1, "output_tokens": 2}, "stop_reason": "end_turn"}
    assert core._anthropic_response(payload).choices[0].message.content == "first\nsecond"
    for reason in ("model_context_window_exceeded", "pause_turn"):
        with pytest.raises(IncompleteCompletionError, match=reason) as caught:
            core._anthropic_response({**payload, "stop_reason": reason})
        assert caught.value.token_usage == (1, 2, 3)


def test_a_completed_stream_needs_a_text_choice(endpoint):
    options, responses, seen = endpoint
    responses.append((200, stream("stop", parts=()), {}))
    with pytest.raises(IncompleteCompletionError, match="no assistant text"):
        generate_diff("files", "goal", on_token=lambda _: None, **options)
    assert len(seen) == 1


@pytest.mark.parametrize("fragment", [
    {"tool_calls": [{"index": 0}]}, {"function_call": {"name": "example"}}, {"refusal": "declined"},
])
def test_tool_and_refusal_fragments_are_not_complete_text(endpoint, fragment):
    options, responses, seen = endpoint
    chunks = [{"choices": [{"delta": {"content": RAW}}]}, {"choices": [{"delta": fragment}]}]
    responses.append((200, "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + stream("stop", ()), {}))
    with pytest.raises(IncompleteCompletionError, match="tool call or refusal"):
        generate_diff("files", "goal", on_token=lambda _: None, **options)
    assert len(seen) == 1
    reply = {"choices": [{"message": {"content": RAW, **fragment}}]}
    with pytest.raises(IncompleteCompletionError, match="tool call or refusal"):
        generate_diff("files", "goal", call_llm=lambda **kw: reply)


def test_late_stream_content_after_a_finished_choice_is_rejected(endpoint):
    options, responses, seen = endpoint
    chunks = [{"choices": [{"delta": {"content": "final"}, "finish_reason": "stop"}]},
              {"choices": [{"delta": {"content": "late"}}]}]
    data = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"
    responses.append((200, data, {}))
    tokens = []
    with pytest.raises(IncompleteCompletionError):
        generate_diff("files", "edit", on_token=tokens.append, **options)
    assert tokens == ["final"]
    assert len(seen) == 1


@pytest.mark.parametrize("reason", ["length", "content_filter", "tool_calls", "cancelled", "error"])
def test_detailed_repair_records_incomplete_response_without_writing(endpoint, fake_tiktoken, reason):
    options, responses, seen = endpoint
    original = {"app.py": "def f():\n    print('old')\n"}
    diff = '--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,2 @@\n def f():\n-    print("old")\n+    print("new")\n'
    payload = answer(reason)
    payload["choices"][0]["message"]["content"] = "def f():\n    print('new')\n"
    responses.append((200, payload, {}))
    result = core.smartapply_detailed(diff, original, **options)
    assert result.files == original
    assert result.results[0].status == "failed"
    assert reason in result.results[0].error
    assert len(seen) == 1


def test_markdown_context_and_literal_carriage_return_in_generated_diff():
    patch = "--- a/guide.md\n+++ b/guide.md\n@@ -1,4 +1,4 @@\n ```diff\n old\n ```\n-LF\n+CRLF\r\n"

    def respond(**_kwargs):
        return {"choices": [{"message": {"content": "```diff\n" + patch + "```"}}]}

    assert generate_diff("", "change line endings", call_llm=respond) == patch


@pytest.mark.parametrize("reply", [None, {}, {"choices": []}, {"choices": [{"message": {"content": None}}]}])
def test_missing_assistant_text_is_explained(reply):
    with pytest.raises(ValueError, match="no assistant text"):
        generate_diff("files", "goal", call_llm=lambda **kw: reply)
    with pytest.raises(core.SmartApplyError, match="no assistant text"):
        core._apply_response(reply, "target.txt", 0)
