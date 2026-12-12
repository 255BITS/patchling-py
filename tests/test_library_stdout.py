"""Exercise library diagnostics through the exported functions."""

import logging
import sys
from types import SimpleNamespace

import pytest

import patchling
from patchling import core


FUZZY = '--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,2 @@\n def f():\n-    print("old")\n+    print("new")\n'
ORIGINAL = {"app.py": "def f():\n    print('old')\n"}
UPDATED = "def f():\n    print('new')\n"
RAW = "> Reasoning\nReasoned for 1 seconds\n<think><name>think</name><content>plan</content></think>\n" + UPDATED


@pytest.fixture
def provider(monkeypatch):
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "fixture")
    response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=RAW))])
    completions = SimpleNamespace(create=lambda **_: response)
    monkeypatch.setattr(core, "OpenAI", lambda **_: SimpleNamespace(chat=SimpleNamespace(completions=completions)))


@pytest.mark.parametrize("verbose", [False, True])
def test_file_helpers_preserve_contents_and_stay_quiet(tmp_path, monkeypatch, capsys, verbose):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(core, "VERBOSE", verbose)
    (tmp_path / "skip.bin").write_bytes(b"\xff")
    patchling.save_files({"file.txt": "hello\n"}, tmp_path)
    assert (tmp_path / "file.txt").read_bytes() == b"hello\n"
    assert patchling.load_project_files(tmp_path, tmp_path) == [(str(tmp_path / "file.txt"), "hello\n")]
    assert not patchling.apply_diff(tmp_path, "")
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("verbose", [False, True])
def test_public_model_fallback_is_quiet(provider, monkeypatch, capsys, caplog, verbose):
    monkeypatch.setattr(core, "VERBOSE", verbose)
    with caplog.at_level(logging.DEBUG, logger="patchling"):
        updated = patchling.smartapply(FUZZY, ORIGINAL, max_tokens=128)
        detailed = patchling.smartapply_detailed(FUZZY, ORIGINAL, max_tokens=128)
    assert updated == detailed.files == {"app.py": UPDATED}
    assert detailed.results[0].status == "llm"
    assert ORIGINAL["app.py"] == "def f():\n    print('old')\n"
    assert capsys.readouterr().out == ""
    assert "Repair reply for app.py received" in caplog.text


@pytest.mark.parametrize("verbose", [False, True])
def test_apply_cli_keeps_model_diagnostics(provider, monkeypatch, tmp_path, capsys, verbose):
    from patchling import gptpatch

    monkeypatch.setattr(core, "VERBOSE", False)
    (tmp_path / "app.py").write_text(ORIGINAL["app.py"])
    monkeypatch.setattr(sys, "argv", ["patchling-apply", "--diff", FUZZY, "--project-dir",
                                     str(tmp_path), "--dumb", "--max_tokens", "128", "--nobeep",
                                     *(["--verbose"] if verbose else [])])
    assert gptpatch.main() == 0
    output = capsys.readouterr().out
    assert "Removal line mismatch." in output
    assert "Repair reply for app.py received" in output
    assert output.index("Repair reply") < output.index("Updated app.py") < output.index("Apply finished")
    assert ("Swallowed reasoning > Reasoning" in output) is verbose
    assert ("Swallowed thoughts plan" in output) is verbose
    assert (tmp_path / "app.py").read_text() == UPDATED


@pytest.mark.parametrize("ending", ["\n", "\r", "\r\n"])
def test_repair_removes_only_wrapper_separators(ending):
    source = ending + "    text  " + ending * 2
    wrappers = "> Reasoning\nsteps\nReasoned for 1 seconds" + ending + "  <think>more</think>" + ending
    assert core._strip_apply_reasoning(wrappers + source, preserve_whitespace=True) == source
    assert core._strip_apply_reasoning(source + "<think>unfinished", preserve_whitespace=True) == source
