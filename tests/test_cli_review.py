"""Review commands keep the original project and any prior proposal intact."""

from pathlib import Path
import sys
from unittest.mock import Mock

import pytest

from patchling import core

DIFF = "--- a/title.txt\n+++ b/title.txt\n@@ -1 +1 @@\n-Tea\r\n+Café\r\n"


@pytest.fixture
def review(monkeypatch, tmp_path, fake_tiktoken):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(core, "VERBOSE", False)
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "test-key")
    monkeypatch.setattr(sys, "argv", ["patchling", "--call", "--nobeep", "Rename the café", "title.txt"])
    Path("title.txt").write_bytes(b"Tea\r\n")
    request = Mock(return_value=("", DIFF, 1, 2, 3))
    monkeypatch.setattr(core, "call_llm_for_diff", request)
    return request


def test_call_proposes_without_touching_source(review):
    assert core.main() == 0
    assert review.call_args.args[1] == "Rename the café"
    assert Path("diff.patch").read_bytes() == DIFF.encode()
    assert Path("title.txt").read_bytes() == b"Tea\r\n"


@pytest.mark.parametrize("bad_response", ["", "  ", "just prose"])
def test_unusable_generation_fails_without_saving(review, bad_response):
    review.return_value = ("", bad_response, 1, 2, 3)
    assert core.main() == 1
    assert not Path("diff.patch").exists()


@pytest.mark.parametrize("symlink", [False, True])
def test_existing_output_stops_before_generation(review, symlink):
    path = Path("diff.patch")
    if symlink:
        path.symlink_to("missing-file")
    else:
        path.write_text("earlier work")
    assert core.main() == 1
    review.assert_not_called()
    if symlink:
        assert path.is_symlink()
        assert not Path("missing-file").exists()
    else:
        assert path.read_text() == "earlier work"


def test_racing_writer_wins_and_proposal_is_visible(review, capsys):
    def generate(*args, **kwargs):
        Path("diff.patch").write_text("other proposal")
        return "", DIFF, 1, 2, 3

    review.side_effect = generate
    assert core.main() == 1
    assert Path("diff.patch").read_text() == "other proposal"
    assert "+Café" in capsys.readouterr().out
    assert not list(Path(".").glob(".patchling-*"))


def test_apply_takes_precedence_over_call(review, monkeypatch):
    Path("diff.patch").write_text("other proposal")
    monkeypatch.setattr(sys, "argv", sys.argv + ["--apply"])
    apply = Mock(return_value=core.SmartApplyResult())
    monkeypatch.setattr(core, "smart_apply_patch", apply)
    assert core.main() == 0
    assert apply.call_args.args[1:3] == (DIFF, "Rename the café")
    assert Path("diff.patch").read_text() == "other proposal"
