import sys
from io import BytesIO
from unittest.mock import Mock

import pytest

from patchling import core, generate_diff


@pytest.fixture
def completion(monkeypatch):
    call = Mock(return_value=("", "test diff", 0, 0, 0))
    monkeypatch.setattr(core, "call_llm_for_diff", call)
    return call


@pytest.mark.parametrize(
    "text",
    [
        None,
        "",
        "Use type hints.",
        "Keep comments.\nPreserve tabs.",
        "x" * 5000,
        "http://example.invalid/guide",
        "https://example.invalid/guide",
    ],
    ids=["none", "empty", "literal", "multiline", "long", "http", "https"],
)
def test_generate_diff_prepends_text(text, completion, monkeypatch):
    fetch = Mock(side_effect=AssertionError("unexpected URL fetch"))
    monkeypatch.setattr("urllib.request.urlopen", fetch)
    assert generate_diff("env", "goal", prepend=text) == "test diff"
    prefix = text + "\n" if text else ""
    assert completion.call_args.args[0] == prefix + 'Output a full unified git diff into a "```diff" block.'
    fetch.assert_not_called()


def test_generate_diff_warns_for_legacy_file(tmp_path, completion):
    path = tmp_path / "style guide.txt"
    path.write_text("Keep public names.", encoding="utf-8")
    with pytest.warns(DeprecationWarning, match="instruction text") as warning:
        generate_diff("env", "goal", prepend=str(path))
    assert warning[0].filename == __file__
    assert completion.call_args.args[0].startswith("Keep public names.\nOutput a full unified git diff")


@pytest.mark.parametrize("source", ["literal", "file", "url"])
def test_cli_prepend(tmp_path, monkeypatch, fake_tiktoken, source):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(core.shutil, "which", lambda command: None)
    text = "Keep public names."
    fetch = Mock(return_value=BytesIO(text.encode("utf-8")))
    monkeypatch.setattr("urllib.request.urlopen", fetch)
    if source == "file":
        value = "style guide.txt"
        (tmp_path / value).write_text(text, encoding="utf-8")
    elif source == "url":
        value = "https://example.invalid/guide"
    else:
        value = text

    monkeypatch.setattr(sys, "argv", ["patchling", "goal", "--prepend", value])
    with pytest.raises(SystemExit) as result:
        core.main()
    assert result.value.code == 0
    assert (tmp_path / "prompt.txt").read_text().startswith(text + "\nOutput a full unified git diff")
    if source == "url":
        fetch.assert_called_once_with(value, timeout=30)
    else:
        fetch.assert_not_called()
