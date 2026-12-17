"""The author handoff is optional, scoped and entirely offline."""

import json
import sys
from pathlib import Path

import pytest

from patchling import core, gptpatch
from patchling._hunks import digest
from patchling._journal import Journal

SOURCE = "first\nold\nlast\nmiddle\nstart\ncurrent\nend\n"
STAGED = SOURCE.replace("old", "ready")
FINISHED = STAGED.replace("current", "corrected")
PATCH = (
    "--- a/done\n+++ b/done\n@@ -1 +1 @@\n-before_private\n+after_private\n"
    "--- a/open\n+++ b/open\n@@ -1,3 +1,3 @@\n first\n-old\n+ready\n last\n"
    "@@ -5,3 +5,3 @@\n start\n-stale\n+corrected\n end\n"
)
REPLY = "--- a/open\n+++ b/open\n@@ -5,3 +5,3 @@\n start\n-current\n+corrected\n end\n"
EXPORT = ["--export-pending", "open", "--packet", "input.json"]
STAGE = ["--stage-correction", "answer.patch", "--packet", "input.json"]


def snapshot():
    return {p: (p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes()) for p in Path(".").rglob("*") if p.is_file()}


@pytest.fixture
def cli(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "trust"))
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "SECRET_TEST_KEY")
    for name in ("_model_repair", "call_llm", "OpenAI", "_get_token_encoding"):
        monkeypatch.setattr(core, name, lambda *a, **k: pytest.fail("unexpected external operation"))
    Path("done").write_text("before_private\n")
    Path("open").write_text(SOURCE)
    Path("dep").write_text("read_only_detail\n")
    Path("answer.patch").write_text(REPLY)

    def execute(*args, code=0, create=False):
        base = ["--recovery-dir", "run"] if create else ["--resume", "run"]
        monkeypatch.setattr(sys, "argv", ["patchling-apply", "--nobeep", "--diagnostics", *base, *args])
        if code == 2:
            with pytest.raises(SystemExit, match="2"):
                gptpatch.main()
            capsys.readouterr()
            return
        status = gptpatch.main()
        out, err = capsys.readouterr()
        report = json.loads(out)
        assert status == code, (err, report)
        assert report["ok"] == (code == 0)
        assert all(t not in out + err for t in ("SECRET_TEST_KEY", "before_private", "after_private",
                                                "read_only_detail", "corrected"))
        return report
    return execute


def initial(cli):
    cli("--diff", PATCH, code=1, create=True)
    assert Path("done").read_text() == "after_private\n" and Path("open").read_text() == SOURCE


def test_preview_export_author_stage_and_resume(cli):
    initial(cli)
    done = snapshot()[Path("done")]
    before = snapshot()
    preview = cli("--export-pending", "open")["packet"]
    assert not preview["saved"] and before == snapshot()
    assert preview["estimated_tokens"] > 0 and preview["dependencies"] == 0
    out = cli(*EXPORT)["packet"]
    assert out == dict(preview, saved=True)
    path = Path("input.json")
    assert path.stat().st_size == preview["bytes"] and not path.stat().st_mode & 0o077
    assert digest(path.read_text()) == preview["sha256"]
    packet = json.loads(path.read_bytes())
    assert packet["staged_text"] == STAGED and packet["staged_sha256"] == digest(STAGED)
    assert packet["source_sha256"] == digest(SOURCE)
    assert packet["expected_output_paths"] == ["open"]
    assert "ready" in packet["staged_hunks"][0]["patch"]
    problem, = packet["pending_hunks"]
    assert "stale" in problem["patch"] and "current\n" in problem["context"]["rows"]
    assert all(s not in path.read_text() for s in ("private", "read_only_detail", "SECRET_TEST_KEY"))
    assert cli(*EXPORT, code=1)["errors"] == [{"reason": "packet_exists"}]
    original = snapshot()
    result = cli(*STAGE, "--check")
    assert not result["packet"]["staged"] and snapshot() == original
    result = cli(*STAGE)
    assert result["packet"]["staged"]
    assert Path("open").read_text() == SOURCE
    staged = snapshot()
    assert cli(*STAGE)["packet"]["staged"] and snapshot() == staged
    assert cli("--check")["hunks"][0]["stage"] == "author"
    assert snapshot() == staged
    report = cli("--local-only")
    assert report["apply"]["changed"] == ["open"] and report["repair"]["requests"] == 0
    assert report["recovery"]["generations"] == 0
    assert Path("open").read_text() == FINISHED
    assert snapshot()[Path("done")] == done and Path("run/proposal.patch").read_text() == PATCH
    last = snapshot()
    assert not cli("--local-only")["apply"]["changed"] and snapshot() == last


def test_explicit_dependency_is_read_only_and_revalidated(cli):
    initial(cli)
    cli(*EXPORT, "--dependency", "dep")
    deps = json.loads(Path("input.json").read_bytes())["dependencies"]
    assert deps == {"dep": {"content": "read_only_detail\n", "sha256": digest("read_only_detail\n")}}
    Path("dep").write_text("edited\n")
    assert cli(*STAGE, code=1)["errors"] == [{"reason": "stale_packet"}]
    Path("dep").write_text("read_only_detail\n")
    Path("answer.patch").write_text(REPLY + REPLY.replace("open", "dep"))
    assert cli(*STAGE, code=1)["errors"] == [{"reason": "correction_out_of_scope"}]
    Path("answer.patch").write_text(REPLY)
    cli(*STAGE)
    Path("dep").write_text("edited\n")
    before = snapshot()
    assert cli("--local-only", code=1)["errors"] == [{"reason": "stale_dependency"}]
    assert before == snapshot()


def test_dependency_cannot_change_during_the_same_resume(cli):
    cli("--diff", PATCH, "--local-only", code=1, create=True)
    before = snapshot()
    assert cli(*EXPORT, "--dependency", "done", code=1)["errors"] == [{"reason": "pending_dependency"}]
    assert before == snapshot()


def test_completed_file_is_an_explicit_read_only_input(cli):
    initial(cli)
    cli(*EXPORT, "--dependency", "done")
    data = json.loads(Path("input.json").read_bytes())
    assert data["dependencies"]["done"]["content"] == "after_private\n"
    assert data["expected_output_paths"] == ["open"]
    cli(*STAGE)
    assert cli("--local-only")["apply"]["changed"] == ["open"]


def test_packet_destination_cannot_shadow_a_planned_creation(cli):
    patch = PATCH + "--- /dev/null\n+++ b/future\n@@ -0,0 +1 @@\n+value\n"
    cli("--diff", patch, "--local-only", code=1, create=True)
    before = snapshot()
    assert cli("--export-pending", "open", "--packet", "future", code=1)["errors"] == [{"reason": "reserved_path"}]
    assert before == snapshot()


@pytest.mark.parametrize("name", ["open", "done", "run/proposal.patch", "input.json", "answer.patch"])
def test_packet_tampering_or_stale_project_never_changes_a_file(cli, name):
    initial(cli)
    cli(*EXPORT)
    Path(name).write_text('{"version": 1}')
    before = snapshot()
    assert cli(*STAGE, code=1)["errors"]
    assert snapshot() == before


@pytest.mark.parametrize("answer", [
    REPLY.replace("open", "done"), REPLY.replace("open", "../away"),
    REPLY.replace("open", "/outside"), REPLY + REPLY.replace("open", "newfile"),
    REPLY.replace("current", "wrong deletion"), REPLY.replace("current", "corrected"),
    "--- a/open\n+++ /dev/null\n@@ -1 +0,0 @@\n-current\n", "garbage\n",
])
def test_correction_must_be_a_complete_single_path_update(cli, answer):
    initial(cli)
    cli(*EXPORT)
    Path("answer.patch").write_text(answer)
    before = snapshot()
    cli(*STAGE, code=1)
    assert snapshot() == before


@pytest.mark.parametrize("name", ["open", "missing", "run/manifest.json", "trust/patchling/recovery.key",
                                  "../not-an-input", "dep-link", "/outside"])
def test_packet_never_follows_unsafe_dependencies(cli, name):
    initial(cli)
    Path("dep-link").symlink_to("dep")
    before = snapshot()
    cli(*EXPORT, "--dependency", name, code=1)
    assert snapshot() == before


@pytest.mark.parametrize("flags", [
    ["--export-pending", "open", "--packet", "new", "--check"],
    ["--stage-correction", "patch"], STAGE + ["--dependency", "dep"], EXPORT + ["--local-only"],
    STAGE + ["--repair-pending"], EXPORT + ["--validate", '["tool"]'], ["--packet", "packet"],
    ["--dependency", "dep"], STAGE + ["--diagnostic-excerpts", "extra"],
])
def test_packet_options_are_explicit_and_offline(cli, flags):
    initial(cli)
    before = snapshot()
    cli(*flags, code=2)
    assert snapshot() == before


def test_packet_includes_repeated_and_blocked_sections(cli):
    more = "--- a/open\n+++ b/open\n@@ -5,3 +5,3 @@\n start\n-corrected\n+final\n end\n"
    cli("--diff", PATCH + more, code=1, create=True)
    cli(*EXPORT)
    packet = json.loads(Path("input.json").read_bytes())
    assert [(h["section"], h["status"]) for h in packet["pending_hunks"]] == [(1, "pending"), (2, "blocked")]
    assert "final" in packet["pending_hunks"][1]["patch"]
    Path("answer.patch").write_text(REPLY + more)
    cli(*STAGE)
    cli("--local-only")
    assert Path("open").read_text() == FINISHED.replace("corrected", "final")


@pytest.mark.parametrize("skipped", ["return", "old"])
def test_export_recomputes_legacy_gap_without_rewriting_checkpoint(cli, skipped):
    source = f"start\nold\n{skipped}\nend\n"
    Path("open").write_text(source)
    cli("--diff", "--- a/open\n+++ b/open\n@@ -1,3 +1,3 @@\n start\n-old\n+new\n end\n",
        code=1, create=True)
    # Model an authenticated 0.9.9 receipt with the wrong positional vote.
    with Journal("run", ".", resume=True).open() as journal:
        previous, = journal.data["rounds"][0]["files"]["open"]["hunks"]
        assert previous["reason"] == "unverified_gap"
        previous.pop("gaps", None)
        previous.pop("gap_ambiguous", None)
        previous.update(source_line=1, column=2)
        journal.save()
    before = snapshot()
    cli(*EXPORT)
    output = snapshot()
    output.pop(Path("input.json"))
    assert output == before
    evidence, = json.loads(Path("input.json").read_bytes())["pending_hunks"]
    if skipped == "return":
        assert evidence["gaps"] == [{"source": [3, 1], "patch_row": 4}]
        assert evidence["source_line"] == 3 and evidence["column"] == 1
        assert "return\n" in evidence["context"]["rows"]
    else:
        assert evidence["gap_ambiguous"]
        assert not set(evidence) & {"source_line", "column", "gaps", "context"}


def test_context_accounts_for_a_prior_completed_section(cli):
    prefix = "--- a/open\n+++ b/open\n@@ -1,3 +1,4 @@\n first\n-old\n+ready\n+extra\n last\n"
    later = "--- a/open\n+++ b/open\n@@ -5,3 +5,3 @@\n start\n-stale\n+corrected\n end\n"
    cli("--diff", prefix + later, code=1, create=True)
    cli(*EXPORT)
    packet = json.loads(Path("input.json").read_bytes())
    assert packet["staged_text"] == STAGED.replace("ready\n", "ready\nextra\n")
    pending, = packet["pending_hunks"]
    assert pending["source_line"] == 7 and pending["section"] == 2
    assert "current\n" in pending["context"]["rows"]
