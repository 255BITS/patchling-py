"""Patchling function tools for the OpenAI Agents SDK."""

from collections.abc import Mapping

from agents import FunctionTool, function_tool

from ._edits import FileEdits


def create_tools(files: Mapping[str, str]) -> list[FunctionTool]:
    """Register the returned tools in Agent(tools=...). Each call uses this snapshot."""
    edits = FileEdits(files)
    return [function_tool(edits.patchling_edit_files), function_tool(edits.patchling_apply_diff)]
