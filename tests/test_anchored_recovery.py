"""Offline synthetic contract shared with the browser/Node and Rust ports."""

import json
from pathlib import Path

import pytest

from patchling import apply_anchored, core, plan_anchored

CASES = json.loads((Path(__file__).parent / "fixtures/anchored-recovery.json").read_text())


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["id"])
def test_anchored_application(case, monkeypatch):
    def forbid(*args, **kwargs):
        pytest.fail("offline path tried a model")

    monkeypatch.setattr(core, "_model_repair", forbid)
    original = case["original"].copy()
    if case.get("refused"):
        with pytest.raises(ValueError):
            apply_anchored(case["diff"], original)
    else:
        assert apply_anchored(case["diff"], original) == case["expected"]
        plan = plan_anchored(case["diff"], original)
        assert plan.files == case["expected"] and not plan.pending and not plan.staged
    assert original == case["original"]


@pytest.mark.parametrize("case", [c for c in CASES if "preview" in c], ids=lambda c: c["id"])
def test_preview_keeps_incomplete_files_private(case):
    original = case["original"].copy()
    plan = plan_anchored(case["diff"], original)
    expected = case["preview"]
    assert plan.files == expected["files"]
    assert plan.staged == expected["staged"]
    assert plan.pending == expected["pending"]
    for row, fields in zip(plan.hunks, expected["hunks"], strict=True):
        assert {k: row[k] for k in fields} == fields
    assert original == case["original"]


def test_unbounded_header_is_refused_without_parsing_an_integer():
    diff = "--- a/f\n+++ b/f\n@@ -1," + "9" * 5000 + " +1 @@\n-old\n+new\n"
    with pytest.raises(ValueError, match="Invalid hunk"):
        plan_anchored(diff, {"f": "old\n"})


@pytest.mark.parametrize("name", ["comment and recount", "complete postimage", "insertion replay", "old and satisfied"])
def test_smart_callers_opt_in_without_spending(name, monkeypatch):
    import asyncio

    def forbid(*args, **kwargs):
        pytest.fail("a recoverable edit tried a model")

    monkeypatch.setattr(core, "_model_repair", forbid)
    monkeypatch.setattr(core, "AsyncOpenAI", forbid)
    case = next(item for item in CASES if item["id"] == name)
    args = case["diff"], case["original"].copy()
    assert core.smartapply(*args, anchored_context=True) == case["expected"]
    detailed = core.smartapply_detailed(*args, anchored_context=True)
    assert detailed.files == case["expected"]
    assert detailed.results[0].status in ("clean", "adapted")
    assert asyncio.run(core.asmartapply(*args, anchored_context=True)) == case["expected"]
    assert args[1] == case["original"]


@pytest.mark.parametrize("name", ["duplicate anchors", "competing contiguous span",
                                  "competing preimage and postimage", "ambiguous postimage",
                                  "overlapping matches", "invalid operation", "zero line number",
                                  "single edit directive", "single edit statement", "single edit literal"])
def test_unsafe_smart_matches_do_not_fall_through(name, monkeypatch):
    def forbid(*args, **kwargs):
        pytest.fail("unsafe input tried a model")

    monkeypatch.setattr(core, "_model_repair", forbid)
    case = next(item for item in CASES if item["id"] == name)
    outcome = core.smartapply_detailed(case["diff"], case["original"], anchored_context=True)
    assert outcome.files == case["original"]
    assert outcome.results[0].status == "failed"


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["id"])
@pytest.mark.parametrize("checkpoint", [False, True])
def test_cli_contract(case, checkpoint, tmp_path, monkeypatch, capsys):
    """Exercise the real offline preflight and disk writer without a key."""
    import sys

    from patchling import gptpatch

    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "private"))
    monkeypatch.setattr(core, "_model_repair", lambda *a, **kw: pytest.fail("unexpected request"))
    files = {name: text for name, text in case["original"].items() if ".." not in Path(name).parts}
    for name, text in files.items():
        Path(name).write_bytes(text.encode())
    options = ["--recovery-dir", "../run"] if checkpoint else ["--smart-match", "--anchored-context"]
    monkeypatch.setattr(sys, "argv", ["patchling-apply", "--local-only", *options,
                                       "--diagnostics", "--diff", case["diff"]])
    assert gptpatch.main() == int(bool(case.get("refused")))
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["repair"] is None or receipt["repair"]["requests"] == 0
    assert {p.name: p.read_bytes().decode() for p in project.iterdir()} == case.get("expected", files)
    assert not (tmp_path / "f").exists()
    if checkpoint and receipt["ok"]:
        def modification_times():
            return {p: p.stat().st_mtime_ns for p in tmp_path.rglob("*")}

        before = modification_times()
        monkeypatch.setattr(sys, "argv", ["patchling-apply", "--local-only", "--resume", "../run", "--diagnostics"])
        assert gptpatch.main() == 0
        again = json.loads(capsys.readouterr().out)
        assert again["apply"]["changed"] == [] and again["repair"]["requests"] == 0
        assert modification_times() == before
