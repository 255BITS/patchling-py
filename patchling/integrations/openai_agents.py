"""Patchling function tools for the OpenAI Agents SDK."""

from collections.abc import Mapping

from agents import FunctionTool, function_tool

from ._edits import FileEdits, tool_error_message


def _failure(context, error: Exception) -> str:
    return tool_error_message(error)


def create_tools(files: Mapping[str, str]) -> list[FunctionTool]:
    """Register the returned tools in Agent(tools=...). Each call uses this snapshot."""
    edits = FileEdits(files)
    return [
        function_tool(method, failure_error_function=_failure)
        for method in (edits.patchling_edit_files, edits.patchling_apply_diff)
    ]
