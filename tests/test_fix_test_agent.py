import importlib.util
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest


@pytest.fixture
def agent():
    path = Path(__file__).resolve().parents[1] / "agents" / "fix-test-agent.py"
    spec = importlib.util.spec_from_file_location("fix_test_agent", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("approve", [False, True])
def test_agent_reviews_applied_candidate_before_writing_and_running_it(
    approve, agent, tmp_path, monkeypatch, fake_tiktoken
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    subprocess.run(["git", "init", "-q"], check=True)
    Path("tests").mkdir()
    Path("patchling").mkdir()
    source = Path("patchling/value.py")
    source.write_text("value = 0\n")
    Path("tests/test_value.py").write_text(
        "from runpy import run_path\n"
        "def test_value():\n"
        "    assert run_path('patchling/value.py')['value'] == 1\n"
    )
    subprocess.run(["git", "add", "."], check=True)
    prompts = []

    def respond(**request):
        prompts.append(request["messages"][1]["content"])
        diff = "--- a/patchling/value.py\n+++ b/patchling/value.py\n@@ -1 +1 @@\n-value = 0\n+value = 1"
        msg = SimpleNamespace(content=f"```diff\n{diff}\n```")
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)])

    monkeypatch.setattr("patchling.core.call_llm", respond)
    def review(prompt):
        assert source.read_text() == "value = 0\n"
        return "y" if approve else "n"

    monkeypatch.setattr("builtins.input", review)
    if approve:
        assert agent.main() == 0
        assert source.read_text() == "value = 1\n"
    else:
        with pytest.raises(SystemExit, match="Stopped"):
            agent.main()
        assert source.read_text() == "value = 0\n"
    assert len(prompts) == 1
    assert "FAILED tests/test_value.py" in prompts[0]


@pytest.mark.parametrize("path", ["../escape.py", "/tmp/outside.py", "tests/../../outside.py"])
def test_agent_rejects_out_of_scope_paths(agent, path):
    with pytest.raises(ValueError, match="Only Python files"):
        agent.candidate_patch({}, {path: "untrusted"})
