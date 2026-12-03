"""Patchling structured tools for LangChain."""

from collections.abc import Mapping

from langchain_core.tools import StructuredTool

from ._edits import FileEdits


def create_tools(files: Mapping[str, str]) -> list[StructuredTool]:
    """Pass the returned tools to create_agent or invoke them directly."""
    edits = FileEdits(files)
    return [
        StructuredTool.from_function(edits.patchling_edit_files),
        StructuredTool.from_function(edits.patchling_apply_diff),
    ]
