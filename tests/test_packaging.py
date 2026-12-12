"""Checks for the installed distribution and its optional dependencies."""

from configparser import ConfigParser
from importlib.metadata import requires, version
from pathlib import Path
import subprocess
import sys

from packaging.requirements import Requirement

import patchling


ROOT = Path(__file__).resolve().parents[1]


def test_installed_version_matches_package():
    assert version("patchling") == patchling.__version__


def test_pyproject_does_not_hardcode_a_second_version():
    text = (ROOT / "pyproject.toml").read_text()
    assert 'dynamic = ["version"]' in text
    assert f'version = "{patchling.__version__}"' not in text
    assert 'attr = "patchling.__version__"' in text


def test_bumpversion_tracks_the_package_constant():
    cfg = (ROOT / ".bumpversion.cfg").read_text()
    parser = ConfigParser(interpolation=None)
    parser.read_string(cfg)
    assert parser["bumpversion"]["current_version"] == patchling.__version__
    assert "patchling/__init__.py" in cfg
    assert "setup.py" not in cfg


def test_setup_py_is_only_a_shim():
    text = (ROOT / "setup.py").read_text()
    assert "pyproject.toml" in text
    assert "version" not in text


def test_tiktoken_is_available_through_the_tokens_extra_only():
    requirements = [Requirement(item) for item in requires("patchling")]
    tiktoken = [req for req in requirements if req.name == "tiktoken"]
    assert tiktoken
    assert not any(req.marker is None or req.marker.evaluate({"extra": ""}) for req in tiktoken)
    assert any(req.marker.evaluate({"extra": "tokens"}) for req in tiktoken)


def test_offline_cli_without_tiktoken(tmp_path, monkeypatch):
    # A fresh interpreter also covers imports on machines with the extra installed.
    script = """
import sys
sys.modules["tiktoken"] = None

def deny_network(event, args):
    if event in ("socket.connect", "socket.getaddrinfo"):
        raise AssertionError(event)

sys.addaudithook(deny_network)
from patchling.core import main

sys.argv = ["patchling", "edit", "hello.txt", "--verbose"]
main()
"""
    (tmp_path / "hello.txt").write_text("abc😀e", encoding="utf-8")
    monkeypatch.setenv("PATH", "")  # Write the preview to a file on every platform.
    monkeypatch.setenv("PYTHONUTF8", "1")
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=tmp_path, capture_output=True, encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr
    prompt = (tmp_path / "prompt.txt").read_text(encoding="utf-8")
    assert "abc😀e" in prompt
    assert f"Including {2:5d} tokens" in result.stdout
    assert f"Preview contains about {(len(prompt) + 3) // 4} text tokens." in result.stdout


def test_cold_offline_encoding_uses_estimate_once(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from patchling import core

    load = Mock(side_effect=OSError("encoding download unavailable"))
    monkeypatch.setitem(sys.modules, "tiktoken", SimpleNamespace(get_encoding=load))
    core._get_token_encoding.cache_clear()
    try:
        assert core.sized_max_tokens("a" * 513, "b") == 129 + 1 + 128
        load.assert_called_once_with("o200k_base")
    finally:
        core._get_token_encoding.cache_clear()
