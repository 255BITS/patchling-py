"""Integration contracts and the examples as a user runs them."""

import asyncio
import json
import runpy
from pathlib import Path

import pytest
from pytest_socket import disable_socket, enable_socket

from patchling import IncompleteCompletionError, SmartApplyError
from patchling.integrations._edits import FileEdits, tool_error_message


EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "integrations"
FILES = {"old.txt": "hello\n", "keep.txt": "untouched\n"}
DIFF = """diff --git a/old.txt b/old.txt
--- a/old.txt
+++ /dev/null
@@ -1 +0,0 @@
-hello
diff --git a/new.txt b/new.txt
--- /dev/null
+++ b/new.txt
@@ -0,0 +1 @@
+hi
"""
EXPECTED = {"diff": DIFF, "changes": {"old.txt": None, "new.txt": "hi\n"}}


@pytest.fixture(autouse=True)
def offline_tools():
    disable_socket(allow_unix_socket=True)
    try:
        yield
    finally:
        enable_socket()


def test_tools_use_a_snapshot_and_report_only_changes(monkeypatch):
    files = dict(FILES)
    edits = FileEdits(files)
    files.pop("old.txt")
    calls = []

    def model(system_prompt, goal, environment, *args, **kwargs):
        calls.append((goal, environment))
        return "", DIFF, 0, 0, 0

    monkeypatch.setattr("patchling.core.call_llm_for_diff", model)
    assert json.loads(edits.patchling_edit_files("Replace the greeting")) == EXPECTED
    assert json.loads(edits.patchling_apply_diff(DIFF)) == EXPECTED
    assert len(calls) == 1
    assert calls[0][0] == "Replace the greeting"
    assert "File: old.txt\nContent:\nhello" in calls[0][1]
    assert files == {"keep.txt": "untouched\n"}


def test_invalid_inputs_fail():
    edits = FileEdits(FILES)
    with pytest.raises(ValueError, match="goal"):
        edits.patchling_edit_files(" ")
    with pytest.raises(ValueError, match="file patch"):
        edits.patchling_apply_diff("no patch here")


@pytest.mark.parametrize("diff, detail", [
    ("", "no file patch"),
    ("--- a/old.txt\n+++ b/different.txt\n@@ -1 +1 @@\n-a\n+b\n", "invalid patch"),
])
def test_goal_failure_describes_the_generated_patch(monkeypatch, diff, detail):
    edits = FileEdits(FILES)
    monkeypatch.setattr("patchling.core.call_llm_for_diff", lambda *a, **kw: ("", diff, 0, 0, 0))
    with pytest.raises(ValueError, match=f"model .*{detail}") as failure:
        edits.patchling_edit_files("Replace the greeting")
    assert "goal" in tool_error_message(failure.value)
    assert json.loads(edits.patchling_apply_diff(DIFF)) == EXPECTED


@pytest.mark.parametrize("status, detail", [(401, "access"), (402, "balance"), (403, "access")])
def test_rejected_tool_calls_explain_what_to_check(status, detail):
    error = RuntimeError("private provider response")
    error.status_code = status
    text = tool_error_message(error)
    assert str(status) in text and detail in text and "private" not in text


def test_tool_hints_do_not_forward_private_details():
    assert "incomplete" in tool_error_message(IncompleteCompletionError("private"))
    assert "snapshot" in tool_error_message(SmartApplyError("private"))
    assert "private" not in tool_error_message(ValueError("private"))
    with pytest.raises(ValueError) as missing:
        FileEdits(FILES).patchling_edit_files("Replace the greeting")
    assert "PATCHLING_LLM_API_KEY" in tool_error_message(missing.value)


@pytest.mark.parametrize("script", ["openai_tools.py", "claude_tools.py", "langchain_tools.py"])
def test_offline_example(script, monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(EXAMPLES))
    runpy.run_path(str(EXAMPLES / script), run_name="__main__")
    assert capsys.readouterr().out == "Hello\n"


def openai_call(name, args):
    from agents import Agent, RunConfig, Runner
    from agents.testing import ScriptedModel, function_call
    from patchling.integrations.openai_agents import create_tools

    call = function_call(name, args, call_id="apply")
    agent = Agent(
        name="Editor",
        tools=create_tools(FILES),
        model=ScriptedModel([[call]]),
        tool_use_behavior="stop_on_first_tool",
    )
    run = Runner.run_sync(agent, "Apply the diff", run_config=RunConfig(tracing_disabled=True))
    return run.final_output


def test_openai_registered_apply_tool():
    assert json.loads(openai_call("patchling_apply_diff", {"diff": DIFF})) == EXPECTED


def test_openai_tool_explains_what_the_caller_can_correct(monkeypatch):
    assert "goal" in openai_call("patchling_edit_files", {"goal": " "})
    assert "file patch" in openai_call("patchling_apply_diff", {"diff": "missing"})
    monkeypatch.setattr("patchling.core.call_llm_for_diff", _private_error)
    text = openai_call("patchling_edit_files", {"goal": "Replace the greeting"})
    assert "provider" in text and "private" not in text


def _private_error(*args, **kwargs):
    raise RuntimeError("private provider response")


def test_claude_registered_apply_tool(monkeypatch):
    monkeypatch.syspath_prepend(str(EXAMPLES))
    from claude_tools import connect
    from patchling.integrations.claude_agent_sdk import create_server

    async def check():
        async with connect(create_server(FILES)["instance"]) as client:
            result = await client.call_tool("patchling_apply_diff", {"diff": DIFF})
            assert json.loads(result.content[0].text) == EXPECTED
            invalid = await client.call_tool("patchling_apply_diff", {"diff": "not a patch"})
            assert invalid.model_dump(by_alias=True)["isError"]
            assert "file patch" in invalid.content[0].text
            monkeypatch.setattr("patchling.core.call_llm_for_diff", _private_error)
            failure = await client.call_tool("patchling_edit_files", {"goal": "Replace the greeting"})
            assert failure.model_dump(by_alias=True)["isError"]
            text = failure.content[0].text
            assert "provider" in text and "private" not in text

    asyncio.run(check())


def test_langchain_registered_goal_tool(monkeypatch):
    from patchling.integrations.langchain import create_tools

    monkeypatch.setattr("patchling.core.call_llm_for_diff", lambda *args, **kwargs: ("", DIFF, 0, 0, 0))
    tools = {tool.name: tool for tool in create_tools(FILES)}
    result = tools["patchling_edit_files"].invoke({"goal": "Replace the greeting"})
    assert json.loads(result) == EXPECTED
