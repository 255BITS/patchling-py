"""Diff and apply prompt contract shared with the JavaScript package."""

import json
from importlib.resources import files

_CONTRACT = json.loads(
    files(__package__).joinpath("parity").joinpath("prompts.json").read_text(encoding="utf-8")
)
DIFF_TOOL_PROMPT = _CONTRACT["diffToolPrompt"]
APPLY_SYSTEM_PROMPT = _CONTRACT["applySystemPrompt"]
APPLY_REGION_PROMPT = _CONTRACT["applyRegionPrompt"]
APPLY_REMINDER = _CONTRACT["applyReminder"]


def model_user_prompt(model: str, system_prompt: str, user_prompt: str) -> str:
    """Repeat the system instructions for the listed model families and their variants."""
    for family in _CONTRACT["modelCapabilities"]["repeatSystemInUser"]:
        if model == family or (model and model.startswith(family + "-")):
            return system_prompt + "\n" + user_prompt
    return user_prompt
