"""Run with python examples/integrations/claude_tools.py."""

import asyncio
import json

from claude_agent_sdk import ClaudeAgentOptions
from fixture import FILES, GOAL, mocked_diff_model

from patchling.integrations.claude_agent_sdk import create_server

# The Claude Agent SDK supports MCP 1.x and 2.x.
try:
    from mcp import Client as connect
except ImportError:
    from mcp.shared.memory import create_connected_server_and_client_session as connect


async def main():
    options = ClaudeAgentOptions(
        tools=[],
        mcp_servers={"patchling": create_server(FILES)},
        allowed_tools=[
            "mcp__patchling__patchling_edit_files",
            "mcp__patchling__patchling_apply_diff",
        ],
    )
    # Exercise the same registered server locally, without starting Claude Code.
    async with connect(options.mcp_servers["patchling"]["instance"]) as client:
        with mocked_diff_model():
            result = await client.call_tool("patchling_edit_files", {"goal": GOAL})
        if result.model_dump(by_alias=True)["isError"]:
            raise RuntimeError(result.content[0].text)
        print(json.loads(result.content[0].text)["changes"]["greeting.txt"], end="")


if __name__ == "__main__":
    asyncio.run(main())
