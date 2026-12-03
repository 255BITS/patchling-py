"""Run with python examples/integrations/openai_tools.py."""

import json

from agents import Agent, RunConfig, Runner
from agents.testing import ScriptedModel, function_call
from fixture import FILES, GOAL, mocked_diff_model

from patchling.integrations.openai_agents import create_tools


def main():
    call = function_call("patchling_edit_files", {"goal": GOAL}, call_id="edit")
    agent = Agent(
        name="Editor",
        model=ScriptedModel([[call]]),
        tools=create_tools(FILES),
        tool_use_behavior="stop_on_first_tool",
    )
    with mocked_diff_model():
        run = Runner.run_sync(agent, GOAL, run_config=RunConfig(tracing_disabled=True))
    print(json.loads(run.final_output)["changes"]["greeting.txt"], end="")


if __name__ == "__main__":
    main()
