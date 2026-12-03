"""Patchling in-process tools for the Claude Agent SDK."""

import asyncio
from collections.abc import Mapping

from claude_agent_sdk import McpSdkServerConfig, create_sdk_mcp_server, tool

from ._edits import FileEdits


def create_server(files: Mapping[str, str]) -> McpSdkServerConfig:
    """Pass the server to ClaudeAgentOptions(mcp_servers={"patchling": server})."""
    edits = FileEdits(files)

    @tool("patchling_edit_files", "Propose edits to the file snapshot from a goal.", {"goal": str})
    async def edit_files(args):
        result = await asyncio.to_thread(edits.patchling_edit_files, args["goal"])
        return {"content": [{"type": "text", "text": result}]}

    @tool("patchling_apply_diff", "Apply a unified diff to the snapshot in memory.", {"diff": str})
    async def apply_diff(args):
        result = await asyncio.to_thread(edits.patchling_apply_diff, args["diff"])
        return {"content": [{"type": "text", "text": result}]}

    return create_sdk_mcp_server(name="patchling", tools=[edit_files, apply_diff])
