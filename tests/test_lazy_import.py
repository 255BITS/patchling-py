"""Offline use must not wait for the provider clients to load."""

import ast
from pathlib import Path
import subprocess
import sys

import pytest

import patchling
from patchling import _lazy, core

HEAVY = ["openai", "requests", "httpx", "tiktoken", "ai_agent_toolbox", "pathspec", "pydantic", "anthropic"]
PATCH = "--- a/f\n+++ b/f\n@@ -1 +1 @@\n-old\n+new\n"


@pytest.mark.parametrize("script, model_code", [
    ("import patchling", False),
    ("from patchling import apply_anchored; assert apply_anchored(PATCH, {'f': 'old\\n'}) == {'f': 'new\\n'}", False),
    ("import patchling; patchling.plan_anchored(PATCH, {'f': 'old\\n'}); patchling.parse_diff_per_file(PATCH)", False),
    ("import patchling; assert patchling.apply_diff('.', PATCH)", False),
    ("from patchling import smartapply; assert smartapply(PATCH, {'f': 'old\\n'}) == {'f': 'new\\n'}", True),
    ("import sys; from patchling.gptpatch import main; sys.argv[1:] = ['--check', '--diff', PATCH]; assert main() == 0",
     True),
    ("from patchling import *; smartapply, transform, filter_relevant", True),
])
def test_offline_use_loads_no_provider_client(script, model_code, tmp_path):
    (tmp_path / "f").write_text("old\n")
    script = f"""
import sys
PATCH = {PATCH!r}
{script}
print(*sorted(set({HEAVY}) & set(sys.modules)), 'patchling.core' in sys.modules, sep=',')
"""
    result = subprocess.run([sys.executable, "-c", script], cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[-1] == str(model_code)


def test_type_checkers_see_the_lazy_names():
    tree = ast.parse(Path(patchling.__file__).read_text(encoding="utf-8"))
    typed = next(node for node in tree.body if isinstance(node, ast.If))
    declared = {
        name.asname or name.name: f".{node.module}:{name.name}" for node in typed.body for name in node.names
    }
    assert declared == {name: source for name, source in patchling._EXPORTS.items() if ":" in source}


def test_every_name_resolves():
    names = {*patchling.__all__, *patchling._EXPORTS}
    assert names <= set(dir(patchling))
    assert all(getattr(patchling, name) is not None for name in names)
    assert patchling.smartapply is core.smartapply
    with pytest.raises(AttributeError, match="no attribute 'missing'"):
        patchling.missing
    with pytest.raises(AttributeError, match="no attribute 'missing'"):
        core.missing


def test_replacing_a_core_function_does_not_change_the_package():
    script = """
from unittest.mock import patch
with patch("patchling.core.smartapply") as fake:
    import patchling
    assert patchling.smartapply is not fake
assert patchling.smartapply is patchling.core.smartapply
"""
    subprocess.run([sys.executable, "-c", script], check=True)


def test_replacing_a_package_function_first_keeps_it_separate_from_core():
    script = """
from unittest.mock import patch
with patch("patchling.smartapply") as fake:
    import patchling
    assert patchling.smartapply is fake
with patch("patchling.core.smartapply") as fake:
    assert patchling.smartapply is not fake
assert patchling.smartapply is patchling.core.smartapply
"""
    subprocess.run([sys.executable, "-c", script], check=True)


@pytest.mark.parametrize("name", ["OpenAI", "AsyncOpenAI", "APITimeoutError", "Toolbox", "XMLParser", "httpx", "requests"])
def test_provider_names_can_be_replaced(name, monkeypatch):
    original = getattr(core, name)
    replacement = object()
    with monkeypatch.context() as patch:
        patch.setattr(core, name, replacement)
        assert core._lazy(name) is replacement
    assert getattr(core, name) is core._lazy(name) is original


def test_lazy_names_load_modules_and_attributes():
    load = _lazy.lazy_names({"__name__": "m", "__package__": "", "set": 1}, {"json": "json", "loads": "json:loads"})
    import json

    assert (load("json"), load("loads"), load("set")) == (json, json.loads, 1)
