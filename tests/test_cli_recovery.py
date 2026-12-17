"""Verify checkpoint and provider transitions through the actual CLI parsers."""

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from patchling import _journal, _recovery, core, gptpatch
from patchling._completion import completion


@pytest.fixture(autouse=True)
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "trust"))
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "SENTINEL_NANOGPT")
    monkeypatch.setenv("OPENAI_API_KEY", "SENTINEL_OPENAI")
    monkeypatch.setattr(core, "OpenAI", lambda **kw: pytest.fail("unexpected model request"))
    monkeypatch.setattr(core, "call_llm", lambda **kw: pytest.fail("unexpected generation"))


def edit(path, before="old", after="new"):
    return f"--- a/{path}\n+++ b/{path}\n@@ -1,3 +1,3 @@\n start\n-{before}\n+{after}\n end\n"


def cli(monkeypatch, capsys, *options, generate=None, code=0, diagnostic=True):
    args = ["--nobeep", *options, "--diagnostics" if diagnostic else "--apply-json"]
    if generate:
        monkeypatch.setattr(sys, "argv", ["patchling", "goal", *generate, "--apply", *args])
        result = core.main()
    else:
        monkeypatch.setattr(sys, "argv", ["patchling-apply", *args])
        result = gptpatch.main()
    out, err = capsys.readouterr()
    assert "SENTINEL" not in out
    report = json.loads(out)
    assert result == code, (err, report)
    assert report["ok"] == (code == 0)
    assert report["version"] == (2 if diagnostic else 1)
    return report


def generation(monkeypatch, result):
    def generate(*a, **kw):
        return "SENTINEL_REPLY", result, 3, 4, 7
    monkeypatch.setattr(core, "call_llm_for_diff", generate)


def tree():
    return {str(p): (p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes())
            for p in Path(".").rglob("*") if p.is_file()}


def setup_three():
    Path("one").write_bytes(b"start\nold\nend\n")
    Path("two").write_bytes(b"\xef\xbb\xbfbegin\r\nold\r\ndone\r\nstart\r\nconflict\r\nend")
    Path("three").write_bytes(b"start\nnew\nend\n")
    return (edit("one") + "--- a/two\n+++ b/two\n@@ -1,3 +1,4 @@\n begin\n-old\n+new\n+extra\n done\n"
            "@@ -4,3 +5,3 @@\n start\n-stale\n+revised\n end\n\\ No newline at end of file\n" + edit("three"))


RESUME = ["--resume", "run", "--local-only"]


def test_generate_resume_skip_and_replay(monkeypatch, capsys):
    diff = setup_three()
    generation(monkeypatch, diff)
    before = tree()
    report = cli(monkeypatch, capsys, "--save-diff", "proposed.patch", "--recovery-dir", "run",
                 generate=["one", "two", "three"], code=1)
    assert report["apply"]["changed"] == ["one"]
    assert report["apply"]["unchanged"] == ["three"]
    assert report["apply"]["failed"] == ["two"]
    assert report["repair"]["requests"] == 0
    assert report["recovery"]["generations"] == 1
    assert [h["status"] for h in report["hunks"]] == ["matched", "matched", "pending", "satisfied"]
    assert Path("one").read_bytes() == b"start\nnew\nend\n"
    assert tree()["two"] == before["two"] and tree()["three"] == before["three"]
    assert Path("proposed.patch").read_bytes() == Path("run/proposal.patch").read_bytes() == diff.encode()
    assert not Path("run").stat().st_mode & 0o077
    assert all(not p.stat().st_mode & 0o077 for p in Path("run").iterdir())
    manifest = json.loads(Path("run/manifest.json").read_bytes())
    item = manifest["rounds"][0]["files"]["two"]
    assert item["staged_sha256"] != item["source_sha256"]
    staged = Path("run", item["staged_sha256"] + ".txt").read_bytes()
    assert b"new\r\nextra\r\ndone" in staged and b"conflict" in staged
    partial = tree()
    cli(monkeypatch, capsys, "--resume", "run", "--check", code=1)
    assert tree() == partial
    Path("two").write_bytes(before["two"][2].replace(b"conflict", b"stale"))
    ready = tree()
    cli(monkeypatch, capsys, "--resume", "run", "--check")
    assert tree() == ready
    resumed = cli(monkeypatch, capsys, *RESUME)
    assert resumed["apply"]["changed"] == ["two"]
    assert resumed["repair"]["requests"] == 0
    assert tree()["one"] == partial["one"] and tree()["three"] == before["three"]
    assert Path("two").read_bytes() == b"\xef\xbb\xbfbegin\r\nnew\r\nextra\r\ndone\r\nstart\r\nrevised\r\nend"
    done = tree()
    final = cli(monkeypatch, capsys, *RESUME)
    assert final["apply"]["changed"] == [] and not final["repair"]["requests"]
    assert tree() == done


def test_local_only_preflight_and_postimage_offset(monkeypatch, capsys):
    diff = setup_three()
    start = tree()
    cli(monkeypatch, capsys, "--local-only", "--recovery-dir", "run", "--diff", diff, code=1)
    assert all(tree()[path] == value for path, value in start.items())
    Path("two").write_bytes(start["two"][2].replace(b"conflict", b"revised"))
    report = cli(monkeypatch, capsys, *RESUME)
    assert report["apply"]["changed"] == ["one", "two"]
    assert Path("two").read_bytes().count(b"revised") == Path("two").read_bytes().count(b"extra") == 1


@pytest.mark.parametrize("failure", ["completed", "concurrent", "manifest", "proposal", "snapshot",
                                     "link", "dirlink", "permissions", "wrong_root", "hardlink"])
def test_resume_fails_closed(monkeypatch, capsys, tmp_path, failure):
    diff = setup_three()
    cli(monkeypatch, capsys, "--recovery-dir", "run", "--diff", diff, code=1)
    name = "run"
    options = []
    if failure == "completed":
        Path("one").write_bytes(b"changed\n")
    if failure == "concurrent":
        Path("two").write_bytes(b"unrelated\n" + Path("two").read_bytes())
    if failure == "manifest":
        path = Path("run/manifest.json")
        data = json.loads(path.read_bytes())
        data["rounds"][0]["files"]["../escape"] = data["rounds"][0]["files"].pop("two")
        path.write_text(json.dumps(data))
    if failure == "proposal":
        Path("run/proposal.patch").write_text(diff.replace("one", "three"))
    if failure == "snapshot":
        next(Path("run").glob("*.txt")).write_text("tamper")
    if failure == "link":
        Path("two").unlink()
        Path("two").symlink_to(tmp_path.parent / "elsewhere")
    if failure == "dirlink":
        Path("other").symlink_to("run")
        name = "other"
    if failure == "permissions":
        Path("run/manifest.json").chmod(0o644)
    if failure == "wrong_root":
        Path("other").mkdir()
        options = ["--project-dir", "other"]
    if failure == "hardlink":
        os.link("two", "alias")
    before = tree() if failure != "link" else None
    report = cli(monkeypatch, capsys, "--resume", name, "--local-only", *options, code=1)
    assert not report["repair"]["requests"]
    if failure in ("completed", "concurrent"):
        assert report["errors"] == [{"reason": "stale_resume"}]
    if failure == "manifest":
        assert report["errors"] == [{"reason": "invalid_manifest"}]
    if before is not None:
        assert tree() == before
    assert not (tmp_path.parent / "escape").exists()


def test_interruption_after_atomic_replace_never_replays_insertion(monkeypatch, capsys):
    Path("one").write_text("start\nend\n")
    diff = edit("one").replace("-old\n", "")
    write = _recovery._write

    def interrupt(*args):
        write(*args)
        raise KeyboardInterrupt

    with monkeypatch.context() as scoped:
        scoped.setattr(_recovery, "_write", interrupt)
        with pytest.raises(KeyboardInterrupt):
            cli(scoped, capsys, "--recovery-dir", "run", "--diff", diff)
    capsys.readouterr()
    current = tree()["one"]
    assert current[-1] == b"start\nnew\nend\n"
    report = cli(monkeypatch, capsys, *RESUME)
    assert report["apply"]["changed"] == []
    assert tree()["one"] == current


def test_ordered_sections_block_after_failure(monkeypatch, capsys):
    Path("one").write_text("start\nstale\nend\n")
    diff = edit("one") + edit("one", "new", "last")
    report = cli(monkeypatch, capsys, "--recovery-dir", "run", "--diff", diff, code=1)
    assert [(d["section"], d["status"]) for d in report["hunks"]] == [(1, "pending"), (2, "blocked")]
    Path("one").write_text("start\nold\nend\n")
    cli(monkeypatch, capsys, *RESUME)
    assert Path("one").read_text() == "start\nlast\nend\n"


def test_local_explanation_redacts_and_bounds(monkeypatch, capsys):
    start = "X" * 400
    Path("one").write_text("start\n" + start + "SENTINEL_OPENAI\nend\n")
    diff = edit("one", start + "SENTINEL_NANOGPT")
    before = tree()
    report = cli(monkeypatch, capsys, "--check", "--smart-match", "--anchored-context", "--diff", diff, code=1)
    assert tree() == before
    h, = report["hunks"]
    assert h["reason"] == "deletion_mismatch" and h["source_line"] == 2
    assert h["column"] == 410 and len(h["expected_sha256"]) == 64
    assert "excerpt" not in str(h) and report["repair"]["requests"] == 0
    cli(monkeypatch, capsys, "--local-only", "--diagnostic-excerpts", "private", "--diff", diff, code=1)
    path = Path("private")
    assert not path.stat().st_mode & 0o077
    assert "SENTINEL" not in path.read_text()
    detail, = json.loads(path.read_bytes())["hunks"]
    assert len(detail["expected_excerpt"]) <= 96 and "[redacted]" in detail["actual_excerpt"]


@pytest.mark.parametrize("mode", ["--local-only", "--check"])
def test_unsafe_targets_no_write(monkeypatch, capsys, mode):
    Path("one").write_text("start\nold\nend\n")
    diff = edit("one") + edit("../away")
    before = tree()
    cli(monkeypatch, capsys, mode, "--smart-match", "--anchored-context", "--diff", diff, code=1)
    assert before == tree()


PREFIX = "clean start\nold_a\nclean end\n"
WINDOW = "begin\nlocal_value\nold_b\nmiddle\nold_c\nlast\n"
REPAIRED = WINDOW.replace("old_b", "new_b").replace("old_c", "new_c")
MIXED = """--- a/one
+++ b/one
@@ -1,3 +1,4 @@
 clean start
-old_a
+new_a
+more
 clean end
@@ -4,6 +5,6 @@
 begin
 stale_value
-old_b
+new_b
 middle
-old_c
+new_c
 last
"""


def mock_repair(monkeypatch, respond):
    calls = []

    def client(**options):
        def create(**request):
            calls.append((options, request))
            reply = respond()
            return completion(reply, {"prompt_tokens": 19, "completion_tokens": 7}, "stop")

        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(core, "OpenAI", client)
    return calls


@pytest.mark.parametrize("openai", [True, False])
def test_repair_only_pending_window_and_retain_usage(monkeypatch, capsys, openai):
    model = "gpt-6-luna" if openai else "vendor/merge"
    flags = ["--openai"] if openai else []
    Path("one").write_text(PREFIX + WINDOW + "private tail\n")
    first = cli(monkeypatch, capsys, "--diff", MIXED, "--recovery-dir", "run", code=1)
    assert first["repair"]["requests"] == 0
    calls = mock_repair(monkeypatch, lambda: REPAIRED)
    report = cli(monkeypatch, capsys, "--resume", "run", "--repair-pending", *flags,
                 "--model", model, "--reasoning-effort", "none")
    assert len(calls) == 1
    connection, request = calls[0]
    assert connection["api_key"] == ("SENTINEL_OPENAI" if openai else "SENTINEL_NANOGPT")
    assert connection["base_url"] == (core._OPENAI_URL if openai else core.DEFAULT_BASE_URL)
    assert request["model"] == model and request["reasoning_effort"] == "none"
    sent = json.dumps(request["messages"])
    assert "stale_value" in sent and "local_value" in sent and "new_b" in sent
    assert "new_a" not in sent and "old_a" not in sent and "private tail" not in sent
    assert report["repair"]["requests"] == report["repair"]["replies"] == 1
    assert report["recovery"]["total_tokens"] == report["repair"]["total_tokens"] == 26
    assert Path("one").read_text() == (
        PREFIX.replace("old_a", "new_a\nmore") + REPAIRED + "private tail\n"
    )
    assert report["hunks"][1]["reason"] == "context_mismatch"
    assert report["hunks"][1]["repair"]["status"] == "accepted"
    again = cli(monkeypatch, capsys, "--resume", "run", "--repair-pending", *flags)
    assert again["repair"]["requests"] == 0
    assert again["recovery"] == report["recovery"]
    assert len(calls) == 1


@pytest.mark.parametrize("bad", ["local_value", "new_b", "truncated", "provider_error"])
def test_rejection_keeps_local_cause_and_never_retries(monkeypatch, capsys, bad):
    Path("one").write_text(PREFIX + WINDOW)
    def respond():
        if bad == "provider_error":
            raise RuntimeError("SENTINEL_error contains private data")
        if bad == "truncated":
            return "begin\n"
        return REPAIRED.replace(bad, "SENTINEL")
    calls = mock_repair(monkeypatch, respond)
    options = ["--repair-pending", "--openai"]
    report = cli(monkeypatch, capsys, "--diff", MIXED, "--recovery-dir", "run", *options, code=1)
    last = report["hunks"][-1]
    assert last["reason"] == "context_mismatch"
    if bad == "provider_error":
        assert last["repair"]["status"] == "unknown" and last["repair"]["reason"] == "provider_error"
    else:
        assert report["apply"]["rejected_repairs"] == ["one"]
        assert last["repair"] == dict(status="rejected", reason="neighborhood_mismatch")
    assert "SENTINEL" not in Path("run/manifest.json").read_text()
    assert Path("one").read_text() == PREFIX + WINDOW
    retry = cli(monkeypatch, capsys, "--resume", "run", *options, code=1)
    assert len(calls) == 1 and retry["repair"]["requests"] == 0
    assert retry["recovery"]["repairs"] == 1


def test_interrupted_paid_call_is_never_submitted_twice(monkeypatch, capsys):
    Path("one").write_text(PREFIX + WINDOW)

    def interrupted():
        raise KeyboardInterrupt

    calls = mock_repair(monkeypatch, interrupted)
    with pytest.raises(KeyboardInterrupt):
        cli(monkeypatch, capsys, "--diff", MIXED, "--recovery-dir", "run", "--repair-pending")
    capsys.readouterr()
    report = cli(monkeypatch, capsys, "--resume", "run", "--repair-pending", code=1)
    assert len(calls) == 1
    assert report["recovery"]["unknown"] == report["recovery"]["repairs"] == 1
    assert report["repair"]["requests"] == 0
    assert Path("one").read_text() == PREFIX + WINDOW


def test_repair_cannot_overwrite_a_concurrent_change(monkeypatch, capsys):
    Path("one").write_text(PREFIX + WINDOW)

    def change():
        Path("one").write_text("concurrent edit\n")
        return REPAIRED

    mock_repair(monkeypatch, change)
    result = cli(monkeypatch, capsys, "--diff", MIXED, "--recovery-dir", "run", "--repair-pending", code=1)
    assert result["errors"] == [{"reason": "stale_write"}]
    assert Path("one").read_text() == "concurrent edit\n"
    cli(monkeypatch, capsys, *RESUME, code=1)


def test_failed_deletion_cannot_trigger_repair(monkeypatch, capsys):
    Path("one").write_text(PREFIX + WINDOW.replace("old_b", "data" * 100))
    result = cli(monkeypatch, capsys, "--diff", MIXED, "--recovery-dir", "run", "--repair-pending", code=1)
    assert result["repair"]["requests"] == 0


def test_diagnostics_distinguish_ordinary_repair_refusal(monkeypatch, capsys):
    Path("one").write_text(PREFIX + WINDOW)
    mock_repair(monkeypatch, lambda: "SENTINEL_REPLY")
    result = cli(monkeypatch, capsys, "--diff", MIXED, "--local-first", code=1)
    assert result["hunks"][1]["reason"] == "context_mismatch"
    assert result["hunks"][1]["repair"]["status"] == "rejected"
    assert result["apply"]["rejected_repairs"] == ["one"]
    assert result["repair"]["total_tokens"] == 26


def test_v1_unmodified_by_recovery_option(monkeypatch, capsys):
    diff = setup_three()
    generation(monkeypatch, diff)
    report = cli(monkeypatch, capsys, "--recovery-dir", "run", generate=["one", "two", "three"],
                 diagnostic=False, code=1)
    assert set(report) == {"version", "ok", "generation", "apply", "repair", "filter"}
    assert set(report["apply"]) == {"failed", "changed", "unchanged", "preflight_failed", "rejected_repairs"}
    assert report["generation"]["total_tokens"] == 7


def test_later_section_can_be_resolved_without_reapplying_the_first(monkeypatch, capsys):
    Path("one").write_text("start\nold\nend\nother\nstale\nfinish\n")
    diff = edit("one", "old", "new\n+extra") + edit("one", "correct", "fixed").replace(
        " start", " other").replace(" end", " finish")
    report = cli(monkeypatch, capsys, "--recovery-dir", "run", "--diff", diff, code=1)
    assert [d["status"] for d in report["hunks"]] == ["matched", "pending"]
    assert Path("one").read_text().startswith("start\nold\n")
    Path("one").write_text(Path("one").read_text().replace("stale", "correct"))
    report = cli(monkeypatch, capsys, *RESUME)
    assert Path("one").read_text() == "start\nnew\nextra\nend\nother\nfixed\nfinish\n"
    assert report["hunks"][1]["source"] == [5, 3]


def test_restored_provider_and_private_project_scan(monkeypatch, capsys):
    Path("one").write_text(PREFIX + WINDOW)
    generation(monkeypatch, MIXED)
    cli(monkeypatch, capsys, "--openai", "--model", "gpt-6.3-astra", "--applymodel", "gpt-6-luna",
        "--apply-reasoning-effort", "none", "--recovery-dir", "run", generate=["one"], code=1)
    calls = mock_repair(monkeypatch, lambda: REPAIRED)
    current = cli(monkeypatch, capsys, "--resume", "run", "--repair-pending")
    assert current["recovery"]["generation_tokens"] == 7
    assert len(calls) == 1
    connection, request = calls[0]
    assert connection["base_url"] == core._OPENAI_URL
    assert request["model"] == "gpt-6-luna" and request["reasoning_effort"] == "none"
    paths = [Path(p) for p, _ in core.load_project_files(".", ".")]
    assert not any(path.is_relative_to(Path.cwd() / "run") for path in paths)
    state = json.loads(Path("run/manifest.json").read_text())
    assert state["usage"] == current["recovery"]
    assert "SENTINEL" not in str(state)


def test_refuse_new_endpoint_on_paid_resume(monkeypatch, capsys):
    generation(monkeypatch, MIXED)
    Path("one").write_text(PREFIX + WINDOW)
    cli(monkeypatch, capsys, "--recovery-dir", "run", generate=["one"], code=1)
    monkeypatch.setenv("PATCHLING_SMARTAPPLY_BASE_URL", "https://different.invalid")
    result = cli(monkeypatch, capsys, "--resume", "run", "--repair-pending", code=1)
    assert result["errors"] == [{"reason": "repair_provider_changed"}]


def test_no_credential_or_journal_change_for_completed_paid_resume(monkeypatch, capsys):
    Path("one").write_text("start\nold\nend\n")
    cli(monkeypatch, capsys, "--diff", edit("one"), "--recovery-dir", "run")
    before = tree()
    monkeypatch.setattr(core, "_cli_provider", lambda *a, **kw: pytest.fail("provider consulted"))
    cli(monkeypatch, capsys, "--resume", "run", "--repair-pending")
    assert before == tree()


def test_lock_prevents_concurrent_resume(monkeypatch, capsys):
    diff = setup_three()
    cli(monkeypatch, capsys, "--diff", diff, "--recovery-dir", "run", code=1)
    with _journal.Journal("run", ".", resume=True).open():
        before = tree()
        report = cli(monkeypatch, capsys, *RESUME, code=1)
        assert report["errors"] == [{"reason": "recovery_busy"}]
        assert tree() == before


def test_reuse_checked_window_after_another_file_hunk_remains_pending(monkeypatch, capsys):
    Path("one").write_text(PREFIX + WINDOW + "begin2\nconflict\nend2\n")
    diff = MIXED + "@@ -10,3 +11,3 @@\n begin2\n-wanted\n+revised\n end2\n"
    calls = mock_repair(monkeypatch, lambda: REPAIRED)
    result = cli(monkeypatch, capsys, "--diff", diff, "--recovery-dir", "run", "--repair-pending", code=1)
    assert len(calls) == 1 and result["hunks"][1]["repair"]["status"] == "accepted"
    assert Path("one").read_text() == PREFIX + WINDOW + "begin2\nconflict\nend2\n"
    Path("one").write_text(Path("one").read_text().replace("conflict", "wanted"))
    result = cli(monkeypatch, capsys, *RESUME)
    assert len(calls) == 1 and result["repair"]["requests"] == 0
    assert result["recovery"]["repairs"] == 1
    assert Path("one").read_text() == PREFIX.replace("old_a", "new_a\nmore") + REPAIRED + "begin2\nrevised\nend2\n"


@pytest.mark.parametrize("mode", ["--check", "--local-only"])
def test_diagnostic_preflight_explains_all_files(monkeypatch, capsys, mode):
    diff = setup_three() + edit("two", "new", "last") + edit("four")
    Path("four").write_bytes(b"start\ndifferent\nend\n")
    before = tree()
    receipt = cli(monkeypatch, capsys, "--diff", diff, mode, "--smart-match", "--anchored-context", code=1)
    assert tree() == before
    assert receipt["apply"]["failed"] == ["four", "two"]
    assert receipt["apply"]["changed"] == []
    assert [d["status"] for d in receipt["hunks"]] == [
        "matched", "matched", "pending", "blocked", "satisfied", "pending"]
    assert receipt["hunks"][3]["reason"] == "prior_section"
    assert receipt["hunks"][-1]["reason"] == "deletion_mismatch"
    assert len(receipt["proposal_sha256"]) == len(receipt["hunks"][0]["source_sha256"]) == 64


def test_private_excerpts_cannot_replace_proposal_target(monkeypatch, capsys):
    diff = "--- /dev/null\n+++ b/new\n@@ -0,0 +1 @@\n+new\n"
    report = cli(monkeypatch, capsys, "--local-only", "--diagnostic-excerpts", "new", "--diff", diff, code=1)
    assert report["errors"] == [{"reason": "conflicting_outputs"}]
    assert not Path("new").exists()


def test_offline_search_receipt(monkeypatch, capsys):
    Path("f.py").write_bytes(b"old\n")
    patch = "f.py\n<<<<<<< SEARCH\nold\n=======\nnew\n>>>>>>> REPLACE\n"
    receipt = cli(monkeypatch, capsys, "--diff", patch, "--local-only")
    assert receipt["apply"]["changed"] == ["f.py"]
    assert Path("f.py").read_bytes() == b"new\n"


def test_redaction_precedes_excerpt_cropping(monkeypatch, capsys):
    first = "SENTINEL" * 30 + "A"
    second = first[:-1] + "B"
    monkeypatch.setenv("OPENAI_API_KEY", first)
    monkeypatch.setenv("NANOGPT_API_KEY", second)
    Path("one").write_text("start\n" + first + "\nend\n")
    cli(monkeypatch, capsys, "--local-only", "--diagnostic-excerpts", "private",
        "--diff", edit("one", second), code=1)
    raw = Path("private").read_text()
    assert "SENTINEL" not in raw
    row, = json.loads(raw)["hunks"]
    assert row["expected_excerpt"] == row["actual_excerpt"] == "[redacted]"


@pytest.mark.parametrize("problem", ["provider", "empty"])
def test_diagnostics_do_not_echo_model_or_exception(monkeypatch, capsys, problem):
    def generate(*args, **kwargs):
        if problem == "provider":
            raise RuntimeError("SENTINEL_EXCEPTION")
        return "SENTINEL_REPLY", "", 2, 3, 5

    Path("one").write_bytes(b"old\n")
    monkeypatch.setattr(core, "call_llm_for_diff", generate)
    monkeypatch.setattr(sys, "argv", ["patchling", "edit", "one", "--apply", "--diagnostics"])
    assert core.main() == 1
    out, err = capsys.readouterr()
    assert "SENTINEL" not in out + err
    assert json.loads(out)["apply"] is None


@pytest.mark.parametrize("failure", ["proposal", "snapshot", "marker", "manifest"])
def test_state_tampered_while_awaiting_reply(monkeypatch, capsys, failure):
    Path("one").write_text(PREFIX + WINDOW)
    Path("two").write_text("start\nold\nend\n")
    diff = edit("two") + MIXED
    before = tree()

    def tamper():
        state = Path("run")
        if failure == "marker":
            marker = state / ".patchling-recovery"
            marker.unlink()
            marker.write_bytes(b"1\n")
            marker.chmod(0o600)
        else:
            target = {"proposal": state / "proposal.patch", "manifest": state / "manifest.json",
                      "snapshot": next(state.glob("*.txt"))}[failure]
            target.write_bytes(b"tampered")
        return REPAIRED

    mock_repair(monkeypatch, tamper)
    result = cli(monkeypatch, capsys, "--diff", diff, "--recovery-dir", "run", "--repair-pending", code=1)
    assert result["errors"][0]["reason"] in {"digest_mismatch", "invalid_manifest", "unsafe_recovery_file"}
    for file, state in before.items():
        assert tree()[file] == state


@pytest.mark.parametrize("reason", ["length", "refusal"])
def test_incomplete_repair_has_known_usage_without_retry(monkeypatch, capsys, reason):
    Path("one").write_text(PREFIX + WINDOW)
    calls = []

    def create(**request):
        calls.append(request)
        return completion("SENTINEL_partial", {"prompt_tokens": 3, "completion_tokens": 7}, reason)

    monkeypatch.setattr(core, "OpenAI", lambda **kw: SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    report = cli(monkeypatch, capsys, "--diff", MIXED, "--recovery-dir", "run", "--repair-pending", code=1)
    assert report["repair"]["total_tokens"] == 10
    assert report["hunks"][1]["repair"] == {
        "status": "rejected", "reason": "truncated_reply" if reason == "length" else "incomplete_reply"}
    receipt = cli(monkeypatch, capsys, "--resume", "run", "--repair-pending", code=1)
    assert receipt["recovery"]["total_tokens"] == 10
    assert receipt["recovery"]["unknown"] == 0
    assert len(calls) == 1 and Path("one").read_text() == PREFIX + WINDOW


@pytest.mark.parametrize("outcome", ["interrupt", "timeout", "empty"])
def test_initial_generation_cannot_be_silently_resubmitted(monkeypatch, capsys, outcome):
    Path("one").write_bytes(b"unchanged\n")
    calls = []

    def generate(*a, **kw):
        calls.append(1)
        assert kw["call_llm"].keywords["max_retries"] == 0
        saved = json.loads(Path("run/manifest.json").read_bytes())
        assert saved["author"]["status"] == "in_flight" and saved["usage"]["generations"] == 1
        if outcome == "interrupt":
            raise KeyboardInterrupt
        if outcome == "timeout":
            raise core.httpx.TimeoutException("SENTINEL_lost")
        return "SENTINEL_empty", "", 3, 4, 7

    monkeypatch.setattr(core, "call_llm_for_diff", generate)
    if outcome == "interrupt":
        with pytest.raises(KeyboardInterrupt):
            cli(monkeypatch, capsys, "--recovery-dir", "run", generate=["one"], code=1)
        capsys.readouterr()
    else:
        cli(monkeypatch, capsys, "--recovery-dir", "run", generate=["one"], code=1)
    receipt = cli(monkeypatch, capsys, "--resume", "run", "--repair-pending", code=1)
    assert receipt["errors"] == [{"reason": "generation_unresolved"}]
    assert receipt["recovery"]["unknown"] == int(outcome != "empty")
    assert receipt["recovery"]["generation_tokens"] == (7 if outcome == "empty" else 0)
    cli(monkeypatch, capsys, "--recovery-dir", "run", generate=["one"], code=1)
    assert len(calls) == 1
    assert Path("one").read_bytes() == b"unchanged\n"


@pytest.mark.parametrize("reason", ["stale_write", "unsafe_target", "preflight_interrupted"])
def test_received_generation_survives_failed_input_snapshot(monkeypatch, capsys, reason):
    Path("one").write_text("start\nold\nend\n")
    diff = edit("one") if reason != "unsafe_target" else edit("../escape")

    def generate(*a, **kw):
        if reason == "stale_write":
            Path("one").write_text("a concurrent change\n")
        return "SENTINEL_reply", diff, 3, 4, 7

    monkeypatch.setattr(core, "call_llm_for_diff", generate)
    if reason == "preflight_interrupted":
        def interrupt(*args):
            raise KeyboardInterrupt
        with monkeypatch.context() as context, pytest.raises(KeyboardInterrupt):
            context.setattr(_journal.Journal, "snapshot", interrupt)
            cli(monkeypatch, capsys, "--recovery-dir", "run", generate=["one"])
        capsys.readouterr()
    else:
        receipt = cli(monkeypatch, capsys, "--recovery-dir", "run", generate=["one"], code=1)
        assert receipt["errors"] == [{"reason": reason}]
        assert receipt["recovery"]["generation_tokens"] == 7
        assert receipt["proposal_sha256"] == _recovery.digest(diff)

    assert Path("run/proposal.patch").read_text() == diff
    saved = json.loads(Path("run/manifest.json").read_text())
    assert saved["rounds"][0]["preflight_error"] == reason
    assert saved["usage"]["unknown"] == 0
    assert saved["usage"]["generation_tokens"] == 7
    assert Path("one").read_text() == ("a concurrent change\n" if reason == "stale_write" else "start\nold\nend\n")
    monkeypatch.setattr(core, "call_llm_for_diff", lambda *a, **kw: pytest.fail("unexpected generation"))
    before = tree()
    for mode in ("--check", "--local-only", "--repair-pending"):
        report = cli(monkeypatch, capsys, "--resume", "run", mode, code=1)
        assert report["errors"] == [{"reason": reason}]
        assert report["recovery"] == saved["usage"]
        assert tree() == before


@pytest.mark.parametrize("failure", [KeyboardInterrupt, FileExistsError])
def test_paid_proposal_survives_external_copy_interruption(monkeypatch, capsys, failure):
    Path("one").write_text("start\nold\nend\n")
    generation(monkeypatch, edit("one"))

    def fail_copy(*args):
        assert Path("run/proposal.patch").read_text() == edit("one")
        saved = json.loads(Path("run/manifest.json").read_text())
        assert saved["rounds"][0]["files"]["one"]["source_sha256"]
        assert saved["usage"]["generation_tokens"] == 7
        raise failure

    monkeypatch.setattr(core, "_save_review_diff", fail_copy)
    flags = ["--save-diff", "external.patch", "--recovery-dir", "run"]
    if failure is KeyboardInterrupt:
        with pytest.raises(failure):
            cli(monkeypatch, capsys, *flags, generate=["one"])
        capsys.readouterr()
    else:
        report = cli(monkeypatch, capsys, *flags, generate=["one"], code=1)
        assert report["errors"] == [{"reason": "save_diff_failed"}]
    assert Path("one").read_text() == "start\nold\nend\n"
    monkeypatch.setattr(core, "call_llm_for_diff", lambda *a, **kw: pytest.fail("unexpected generation"))
    report = cli(monkeypatch, capsys, *RESUME)
    assert report["recovery"]["generations"] == 1
    assert report["apply"]["changed"] == ["one"]
    assert Path("one").read_text() == "start\nnew\nend\n"


def test_checkpoint_keeps_existing_identifier_adaptation(monkeypatch, capsys):
    Path("task.py").write_text("def scale(value):\n    return None\n")
    change = ("--- a/task.py\n+++ b/task.py\n@@ -1,2 +1,2 @@\n"
              " def scale(item):\n-    return None\n+    return 2 * item\n")
    result = cli(monkeypatch, capsys, "--diff", change, "--recovery-dir", "run")
    assert result["hunks"][0]["method"] == "adapted"
    assert Path("task.py").read_text() == "def scale(value):\n    return 2 * value\n"
    assert result["repair"]["requests"] == 0


def test_contiguous_edge_match_survives_an_outer_row_elsewhere(monkeypatch, capsys):
    src = "// Old heading.\nprologue()\nend()\nload_preferences()\nprepare()\nentry = old_label()\ndone()\nsave()\nclose_preferences()\n"
    Path("one").write_text(src)
    diff = ("--- a/one\n+++ b/one\n@@ -1,7 +1,7 @@\n // Old heading.\n load_preferences()\n prepare()\n"
            "-entry = old_label()\n+entry = new_label()\n done()\n save()\n close_preferences()\n")
    report = cli(monkeypatch, capsys, "--recovery-dir", "run", "--diff", diff)
    assert report["hunks"][0]["method"] == "edge context"
    assert Path("one").read_text() == src.replace("entry = old_label()", "entry = new_label()")


def test_gap_evidence_names_only_the_skipped_row(monkeypatch, capsys):
    secret = "SENTINEL_OPENAI" + "x" * 500
    source = "a\nb\n" + secret + "\nc\nd\ne\nf\n"
    Path("one").write_text(source)
    diff = "--- a/one\n+++ b/one\n@@ -1,6 +1,6 @@\n a\n-b\n+B\n c\n d\n e\n f\n"
    result = cli(monkeypatch, capsys, "--diff", diff, "--recovery-dir", "run", "--diagnostic-excerpts",
                 "private", "--repair-pending", code=1)
    row, = result["hunks"]
    assert row["reason"] == "unverified_gap" and row["source_line"] == 3 and row["column"] == 1
    assert row["gaps"] == [{"source": [3, 1], "patch_row": 4}]
    assert row["expected_length"] == 0 and row["actual_length"] == len(secret)
    assert row["actual_sha256"] == _recovery.digest(secret)
    assert "excerpt" not in str(row) and result["repair"]["requests"] == 0
    evidence, = json.loads(Path("private").read_bytes())["hunks"]
    assert evidence["actual_excerpt"] == "[redacted]" and evidence["expected_excerpt"] == ""
    assert Path("one").read_text() == source


def test_ambiguous_gaps_do_not_choose_an_excerpt(monkeypatch, capsys):
    Path("one").write_text("start\nold\nold\nend\n")
    result = cli(monkeypatch, capsys, "--diff", edit("one"), "--recovery-dir", "run",
                 "--diagnostic-excerpts", "private", code=1)
    row, = result["hunks"]
    assert row["gap_ambiguous"] and row["reason"] == "unverified_gap"
    assert not set(row) & {"gaps", "source_line", "column", "actual_sha256", "expected_sha256"}
    assert not json.loads(Path("private").read_bytes())["hunks"]
