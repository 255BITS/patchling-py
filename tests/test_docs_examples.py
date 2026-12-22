"""Run the documented Python examples with no external providers or project writes."""

from contextlib import nullcontext
from pathlib import Path
import re
import runpy
import sys

import pytest
from pytest_socket import disable_socket, enable_socket

from patchling import core

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"
SAMPLES = EXAMPLES / "usage_example.py"
PYTHON_FENCE = re.compile(r"^```python\n(.*?)^```$", re.M | re.S)


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    disable_socket(allow_unix_socket=True)
    try:
        yield
    finally:
        enable_socket()


@pytest.mark.parametrize("page", [
    "README.md", "docs/index.md", "docs/quickstart.md", "docs/api.md", "docs/agents.md",
    "docs/examples/basic.md", "docs/examples/advanced.md", "docs/examples/automation.md",
])
def test_python_snippets(page, monkeypatch):
    """Run each page in order, including the explicitly provider-backed snippets."""
    def complete(**request):
        if "File: color.txt" in request["messages"][-1]["content"]:
            assert request["api_key"] == "fake-openai"
            assert request["base_url"] == "https://api.openai.com/v1"
            assert request["reasoning_effort"] == "xhigh"
            text = "```diff\n--- a/color.txt\n+++ b/color.txt\n@@ -1 +1 @@\n-red\n+blue\n```"
            return {"choices": [{"message": {"content": text}}]}
        if "File: calc.py" in request["messages"][-1]["content"]:
            text = "```diff\n--- a/calc.py\n+++ b/calc.py\n@@ -1 +1 @@\n-def calc():\n+def calculate():\n```"
            return {"choices": [{"message": {"content": text}}]}
        return runpy.run_path(str(SAMPLES))["recorded_completion"](**request)

    def predicate(**request):
        path = request["input"][0]["content"][0]["data"]["path"]
        score = 0.95 if path == "color.txt" else 0.01
        return {"answers": [{"type": "predicate", "name": "relevant", "probability": score}]}

    monkeypatch.setenv("OPENAI_API_KEY", "fake-openai")
    monkeypatch.setattr("patchling._decisions.transport", lambda key: nullcontext(predicate))
    monkeypatch.setattr(core, "call_llm", complete)
    monkeypatch.setattr("builtins.input", lambda _: "y")
    snippets = PYTHON_FENCE.findall((ROOT / page).read_text(encoding="utf-8"))
    assert snippets
    namespace = {}
    for snippet in snippets:
        exec(compile(snippet, page, "exec"), namespace)
    if page == "docs/api.md":
        assert list(namespace["result"].files) == ["color.txt"]
        assert not namespace["result"].errors


@pytest.mark.parametrize("live", [False, True])
def test_usage_example(monkeypatch, capsys, tmp_path, live):
    if live:
        monkeypatch.setenv("PATCHLING_LLM_API_KEY", "test-key")
        monkeypatch.setattr(core, "call_llm", runpy.run_path(str(SAMPLES))["recorded_completion"])
    monkeypatch.setattr(sys, "argv", [str(SAMPLES)] + (["--live"] if live else []))
    runpy.run_path(str(SAMPLES), run_name="__main__")
    assert "Verified both edits in memory" in capsys.readouterr().out
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("code", [0, 1])
def test_check_example_preserves_status_and_source(monkeypatch, capsys, code):
    script = EXAMPLES / "01.fix.py"
    source = Path("title.txt")
    source.write_text("tea\n")
    monkeypatch.setattr(sys, "argv", [
        str(script), "--live", "--file", str(source), "--", sys.executable, "-c", f"raise SystemExit({code})"
    ])
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "test-key")

    def complete(**request):
        assert code == 1
        assert "File: title.txt" in request["messages"][-1]["content"]
        text = "```diff\n--- a/title.txt\n+++ b/title.txt\n@@ -1 +1 @@\n-tea\n+Tea\n```"
        return {"choices": [{"message": {"content": text}}]}

    monkeypatch.setattr(core, "call_llm", complete)
    with pytest.raises(SystemExit) as stopped:
        runpy.run_path(str(script), run_name="__main__")
    assert stopped.value.code == code
    assert ("+Tea" in capsys.readouterr().out) == bool(code)
    assert source.read_text() == "tea\n"


@pytest.mark.parametrize("flag", ["--liv", "--dry-run"])
def test_example_rejects_incomplete_flags_without_sending(monkeypatch, flag):
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "test-key")
    monkeypatch.setattr(core, "call_llm", lambda **kw: pytest.fail("unexpected generation"))
    monkeypatch.setattr(sys, "argv", [str(SAMPLES), flag])
    with pytest.raises(SystemExit) as stopped:
        runpy.run_path(str(SAMPLES), run_name="__main__")
    assert stopped.value.code == 2


def test_failed_proposal_keeps_check_status_and_stdout_clean(monkeypatch, capsys):
    source = Path("a.txt")
    source.write_text("old")
    script = EXAMPLES / "01.fix.py"
    monkeypatch.setattr(sys, "argv", [str(script), "--live", "--file", str(source), "--",
                                     sys.executable, "-c", "raise SystemExit(7)"])
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "test-key")
    monkeypatch.setattr(core, "call_llm", lambda **kw: {"choices": []})
    with pytest.raises(SystemExit) as stopped:
        runpy.run_path(str(script), run_name="__main__")
    assert stopped.value.code == 7
    captured = capsys.readouterr()
    assert not captured.out and "No proposal" in captured.err
