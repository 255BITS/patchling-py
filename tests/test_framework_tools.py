"""Integration contracts and the examples as a user runs them."""

import asyncio
import json
import runpy
from pathlib import Path

import pytest

from patchling.integrations._edits import FileEdits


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


@pytest.mark.parametrize(("script", "module"), [
    ("openai_tools.py", "agents.testing"),
    ("claude_tools.py", "claude_agent_sdk"),
    ("langchain_tools.py", "langchain_core"),
])
def test_offline_example(script, module, monkeypatch, capsys):
    pytest.importorskip(module)
    monkeypatch.syspath_prepend(str(EXAMPLES))
    runpy.run_path(str(EXAMPLES / script), run_name="__main__")
    assert capsys.readouterr().out == "Hello\n"


def test_openai_registered_apply_tool():
    pytest.importorskip("agents.testing")
    from agents import Agent, RunConfig, Runner
    from agents.testing import ScriptedModel, function_call
    from patchling.integrations.openai_agents import create_tools

    call = function_call("patchling_apply_diff", {"diff": DIFF}, call_id="apply")
    agent = Agent(
        name="Editor",
        tools=create_tools(FILES),
        model=ScriptedModel([[call]]),
        tool_use_behavior="stop_on_first_tool",
    )
    run = Runner.run_sync(agent, "Apply the diff", run_config=RunConfig(tracing_disabled=True))
    assert json.loads(run.final_output) == EXPECTED


def test_claude_registered_apply_tool(monkeypatch):
    pytest.importorskip("claude_agent_sdk")
    monkeypatch.syspath_prepend(str(EXAMPLES))
    from claude_tools import connect
    from patchling.integrations.claude_agent_sdk import create_server

    async def check():
        async with connect(create_server(FILES)["instance"]) as client:
            result = await client.call_tool("patchling_apply_diff", {"diff": DIFF})
            assert json.loads(result.content[0].text) == EXPECTED
            invalid = await client.call_tool("patchling_apply_diff", {"diff": "not a patch"})
            assert invalid.model_dump(by_alias=True)["isError"]

    asyncio.run(check())


def test_langchain_registered_goal_tool(monkeypatch):
    pytest.importorskip("langchain_core")
    from patchling.integrations.langchain import create_tools

    monkeypatch.setattr("patchling.core.call_llm_for_diff", lambda *args, **kwargs: ("", DIFF, 0, 0, 0))
    tools = {tool.name: tool for tool in create_tools(FILES)}
    result = tools["patchling_edit_files"].invoke({"goal": "Replace the greeting"})
    assert json.loads(result) == EXPECTED
