"""Both commands merge locally unless the caller allows a model. Count every request on a loopback server."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import shlex
import sys
from threading import Thread
from types import SimpleNamespace

import pytest

from patchling import core, gptpatch

EXACT = "--- a/good.txt\n+++ b/good.txt\n@@ -1 +1 @@\n-old\n+new\n"
# The only context line is gone, so nothing local can place the addition.
STALE = "--- a/bad.txt\n+++ b/bad.txt\n@@ -1 +1,2 @@\n missing\n+added\n"
TOOLS = pytest.mark.parametrize("tool", ["apply", "generate"])


@pytest.fixture
def provider(tmp_path, monkeypatch, fake_tiktoken):
    """A provider that answers generations with `diff` and merges with `merged`."""
    state = SimpleNamespace(diff="", merged="current\nadded", merges=[], generations=[])

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            merge = "Diff to apply:" in body["messages"][-1]["content"]
            (state.merges if merge else state.generations).append(body)
            text = state.merged if merge else f"```diff\n{state.diff}```"
            reply = json.dumps({
                "id": "1", "object": "chat.completion", "created": 1, "model": body["model"],
                "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": text}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, *args):
            pass

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    Path("good.txt").write_text("old\n")
    Path("bad.txt").write_text("current\n")
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        monkeypatch.setenv("PATCHLING_LLM_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
        yield state
        server.shutdown()


def run(monkeypatch, provider, tool, diff, *flags, key="test-key"):
    """Only generation gets a key unless a test passes one for merging."""
    provider.diff = diff
    if tool == "apply":
        argv, main = ["patchling-apply", "--diff", diff], gptpatch.main
    else:
        argv, main = ["patchling", "edit", "good.txt", "bad.txt", "--apply"], core.main
    if key:
        monkeypatch.setenv("PATCHLING_LLM_API_KEY", key)
    else:
        monkeypatch.delenv("PATCHLING_LLM_API_KEY", raising=False)
    monkeypatch.setattr(sys, "argv", [*argv, "--nobeep", *flags])
    return main()


def texts():
    return Path("good.txt").read_text(), Path("bad.txt").read_text()


def run_printed(monkeypatch, out, start):
    """Run the command in the sentence that starts with `start`, exactly as printed."""
    command = shlex.split(re.search(rf"^{start}.*\brun (patchling-apply .*?)\.(?: A repair|$)", out, re.M)[1])
    monkeypatch.setattr(sys, "argv", [*command, "--nobeep"])
    return command, gptpatch.main()


@TOOLS
def test_exact_patch_makes_no_merge_request(monkeypatch, provider, capsys, tool):
    assert run(monkeypatch, provider, tool, EXACT, key=None if tool == "apply" else "test-key") == 0
    assert texts() == ("new\n", "current\n")
    assert not provider.merges and len(provider.generations) == (tool == "generate")
    out = capsys.readouterr().out
    assert "Updated good.txt." in out and "model repairs" not in out


@TOOLS
def test_moved_hunk_still_fits_and_an_adapted_one_is_pointed_out(monkeypatch, provider, capsys, tool):
    Path("good.txt").write_text("first\nsecond\nold\n")
    assert run(monkeypatch, provider, tool, EXACT) == 0
    assert "review this edit" not in capsys.readouterr().out
    Path("bad.txt").write_text("alpha\nbeta\nold value\ngamma\ndelta\n")
    adapted = "--- a/bad.txt\n+++ b/bad.txt\n@@ -1,3 +1,3 @@\n stale\n-old value\n+new value\n gone\n"
    assert run(monkeypatch, provider, tool, adapted) == 0
    assert texts() == ("first\nsecond\nnew\n", "alpha\nbeta\nnew value\ngamma\ndelta\n")
    assert "Updated bad.txt. Some context differed, so review this edit." in capsys.readouterr().out
    assert not provider.merges


@TOOLS
def test_stale_hunk_is_refused_without_a_request(monkeypatch, provider, capsys, tool):
    assert run(monkeypatch, provider, tool, EXACT + STALE) == 1
    # The edit that fits waits too, so that the whole patch can be tried again.
    assert texts() == ("old\n", "current\n")
    assert not provider.merges
    out = capsys.readouterr().out
    assert "Patch refused. No files written." in out
    assert "bad.txt hunk 1: its old lines are not in the file (no_anchor)." in out
    assert "To let a model repair it, run " in out and "--repair" in out and "cost money" in out


@TOOLS
@pytest.mark.parametrize("flag", ["--repair", "--local-first"])
def test_repair_sends_only_the_stale_hunk(monkeypatch, provider, capsys, tool, flag):
    assert run(monkeypatch, provider, tool, EXACT + STALE, flag, "--apply-json") == 0
    assert texts() == ("new\n", "current\nadded\n")
    merge, = provider.merges
    assert merge["model"] == core.DEFAULT_MODEL and "bad.txt" in merge["messages"][-1]["content"]
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["repair"]["requests"] == 1 and receipt["apply"]["changed"] == ["bad.txt", "good.txt"]


@TOOLS
def test_model_first_sends_an_exact_edit(monkeypatch, provider, tool):
    provider.merged = "new"
    assert run(monkeypatch, provider, tool, EXACT, "--model-first") == 0
    assert texts() == ("new\n", "current\n") and len(provider.merges) == 1


@pytest.mark.parametrize("flags,repeated", [
    ([], []),
    (["--save-diff", "my change.patch"], []),
    (["--applymodel", "chosen", "--apply-reasoning-effort", "low"], ["--model", "chosen", "--reasoning-effort", "low"]),
])
def test_refused_proposal_can_be_repaired_without_another_generation(
    monkeypatch, provider, capsys, flags, repeated,
):
    assert run(monkeypatch, provider, "generate", EXACT + STALE, *flags) == 1
    out = capsys.readouterr().out
    saved = flags[1] if "--save-diff" in flags else "diff.patch"
    assert Path(saved).read_text().strip() == (EXACT + STALE).strip()
    command, status = run_printed(monkeypatch, out, "To let a model repair it")
    assert command == ["patchling-apply", "--repair", *repeated, saved] and status == 0
    assert texts() == ("new\n", "current\nadded\n")
    assert len(provider.generations) == len(provider.merges) == 1


def test_refused_proposals_take_the_next_free_name(monkeypatch, provider, capsys):
    Path("diff.patch").write_text("mine")
    for name in ("diff-2.patch", "diff-3.patch"):
        assert run(monkeypatch, provider, "generate", STALE, "--apply-json") == 1
        assert f"Saved the proposal to {name}." in capsys.readouterr().err
        assert Path(name).read_text().strip() == STALE.strip()
    assert Path("diff.patch").read_text() == "mine"
    assert run(monkeypatch, provider, "generate", STALE) == 1
    assert run_printed(monkeypatch, capsys.readouterr().out, "To let a model repair it")[1] == 0
    assert texts() == ("old\n", "current\nadded\n")
    # A later scan of the directory must not send old proposals to a model.
    names = {Path(path).name for path, _ in core.load_project_files(".", ".")}
    assert names == {"good.txt", "bad.txt"}


@pytest.mark.parametrize("flags", [[], ["--diagnostics"]])
def test_proposal_that_cannot_be_saved_is_printed_without_colour(monkeypatch, provider, capsys, flags):
    def full(path, diff):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(core, "_save_review_diff", full)
    assert run(monkeypatch, provider, "generate", STALE, *flags) == 1
    captured = capsys.readouterr()
    shown = captured.err if flags else captured.out
    assert "Could not save the proposal to diff.patch: Permission denied." in shown and "Saved" not in shown
    # Diagnostic logs must not hold source text.
    assert (STALE in shown) == (not flags)


CLASSES = "\n\n".join(f"class {name}:\n    def size(self):\n        return 1\n" for name in "ABC")


@TOOLS
@pytest.mark.parametrize("source,diff,why", [
    ("import os\nimport sys\nimport json\n", "@@ -1,2 +1,3 @@\n import os\n import sys\n+import json\n",
     "several places fit, or its added lines are already there (ambiguous_match)"),
    (CLASSES, "@@ -100,2 +100,2 @@ class A:\n     def size(self):\n-        return 1\n+        return 2\n",
     "several places fit, or its added lines are already there (ambiguous_match)"),
    (CLASSES, "@@ -2,0 +3 @@\n+        check()\n", "it has no unchanged lines (no_anchor)"),
])
def test_command_after_an_anchored_refusal_cannot_guess(monkeypatch, provider, capsys, tool, source, diff, why):
    Path("good.txt").write_text(source)
    assert run(monkeypatch, provider, tool, "--- a/good.txt\n+++ b/good.txt\n" + diff, "--anchored-context") == 1
    out = capsys.readouterr().out
    # A reply is only accepted if it equals the guess, so paying for one is no help.
    assert f"good.txt hunk 1: {why}." in out and "--repair" not in out
    if tool == "generate":
        command, status = run_printed(monkeypatch, out, "Add unchanged lines")
        assert command == ["patchling-apply", "--anchored-context", "diff.patch"] and status == 1
    assert Path("good.txt").read_text() == source and not provider.merges


def test_printed_repair_keeps_anchored_matching(monkeypatch, provider, capsys):
    """Without the flag, the repeated import below would be added again."""
    Path("good.txt").write_text("import os\nimport sys\nimport json\n")
    repeated = "--- a/good.txt\n+++ b/good.txt\n@@ -1,2 +1,3 @@\n import os\n import sys\n+import json\n"
    assert run(monkeypatch, provider, "generate", STALE, "--anchored-context") == 1
    command, status = run_printed(monkeypatch, capsys.readouterr().out, "To let a model repair it")
    assert command == ["patchling-apply", "--repair", "--anchored-context", "diff.patch"] and status == 0
    assert len(provider.merges) == 1 and Path("bad.txt").read_text() == "current\nadded\n"
    Path("diff.patch").write_text(repeated)
    monkeypatch.setattr(sys, "argv", [*command, "--nobeep"])
    assert gptpatch.main() == 1
    assert Path("good.txt").read_text() == "import os\nimport sys\nimport json\n"


SERVICES = "".join(f"{name}:\n  replicas: 1\n  restart: always\n" for name in ("web", "cron", "worker"))


def replicas(line):
    return (f"--- a/good.txt\n+++ b/good.txt\n@@ -{line},2 +{line},2 @@ worker:\n"
            "-  replicas: 1\n+  replicas: 3\n   restart: always\n")


def changed_line():
    return [i for i, line in enumerate(Path("good.txt").read_text().splitlines(), 1) if line == "  replicas: 3"]


@TOOLS
def test_wrong_line_number_does_not_choose_between_copies(monkeypatch, provider, capsys, tool):
    Path("good.txt").write_text(SERVICES)
    other = "--- a/bad.txt\n+++ b/bad.txt\n@@ -1 +1 @@\n-current\n+new\n"
    assert run(monkeypatch, provider, tool, replicas(6) + other, "--apply-json") == 1
    captured = capsys.readouterr()
    assert ("good.txt hunk 1: its old lines are not at line 6 but at lines 2, 5, 8. "
            "The nearest is line 5 (ambiguous_match).") in captured.err
    assert "Correct the line number after @@ in the patch" in captured.err and "--repair" not in captured.err
    receipt = json.loads(captured.out)
    assert not receipt["ok"] and receipt["apply"]["failed"] == ["good.txt"] and not receipt["apply"]["changed"]
    assert texts() == (SERVICES, "current\n") and not provider.merges
    # The right number is enough.
    assert run(monkeypatch, provider, tool, replicas(8)) == 0
    assert changed_line() == [8] and "Review" not in capsys.readouterr().out


def test_nearest_copy_needs_an_explicit_command_and_is_pointed_out(monkeypatch, provider, capsys):
    Path("good.txt").write_text(SERVICES)
    assert run(monkeypatch, provider, "generate", replicas(6), "--diagnostics") == 1
    captured = capsys.readouterr()
    assert {"path": "good.txt", "reason": "ambiguous_match"} in json.loads(captured.out)["errors"]
    command, status = run_printed(monkeypatch, captured.err, "To change the nearest place instead")
    assert command == ["patchling-apply", "--local-only", "--smart-match", "diff.patch"]
    assert status == 0 and changed_line() == [5]
    assert "Review good.txt hunk 1. " in capsys.readouterr().out
    # These modes kept their rule. They say when it decided.
    for flags in (["--check", "--smart-match"], ["--check", "--smart-match", "--apply-json"],
                  ["--repair"], ["--local-first"]):
        Path("good.txt").write_text(SERVICES)
        assert run(monkeypatch, provider, "apply", replicas(6), *flags) == 0
        captured = capsys.readouterr()
        assert ("Review good.txt hunk 1. Its old lines are not at line 6 but in several other places. "
                "The nearest one, at line 5, was taken.") in captured.out + captured.err
        assert changed_line() == ([] if "--check" in flags else [5])
    assert not provider.merges


def test_nearest_copy_is_not_offered_if_another_edit_does_not_fit(monkeypatch, provider, capsys):
    Path("good.txt").write_text(SERVICES)
    assert run(monkeypatch, provider, "generate", replicas(6) + STALE) == 1
    out = capsys.readouterr().out
    # --repair would place the first edit by its wrong number, so it has to wait.
    assert "Correct the line number" in out and "nearest place instead" not in out and "--repair" not in out
    assert "run patchling-apply diff.patch." in out and "bad.txt hunk 1: " in out


def test_order_of_hunks_rules_out_earlier_copies(monkeypatch, provider, capsys):
    Path("good.txt").write_text(SERVICES)
    first = "@@ -3,3 +3,3 @@\n   restart: always\n-cron:\n+cron2:\n   replicas: 1\n"
    diff = replicas(7).replace("@@ -7", first + "@@ -7", 1)
    # The first hunk ends at line 5. Only line 8 is left for the second.
    assert run(monkeypatch, provider, "apply", diff) == 0
    assert changed_line() == [8] and "Review" not in capsys.readouterr().out


@pytest.mark.parametrize("flags", [[], ["--repair"], ["--local-only", "--smart-match"]])
def test_insertion_without_context_is_pointed_out(monkeypatch, provider, capsys, flags):
    diff = "--- a/good.txt\n+++ b/good.txt\n@@ -1,0 +2 @@\n+added\n"
    Path("good.txt").write_text("new first line\none\ntwo\n")
    assert run(monkeypatch, provider, "apply", diff, *flags) == 0
    note = "Review good.txt hunk 1. It has no unchanged lines, so only its line number says where it goes."
    assert note in capsys.readouterr().out
    # An empty or new file has only one place.
    Path("good.txt").write_text("")
    created = "--- /dev/null\n+++ b/made.txt\n@@ -0,0 +1 @@\n+added\n"
    assert run(monkeypatch, provider, "apply", diff.replace("-1,0 +2", "-0,0 +1") + created, *flags) == 0
    assert "Review" not in capsys.readouterr().out
    assert Path("good.txt").read_text() == Path("made.txt").read_text() == "added\n"


@TOOLS
@pytest.mark.parametrize("report,version", [("--apply-json", 1), ("--diagnostics", 2)])
def test_receipts_record_a_local_refusal(monkeypatch, provider, capsys, tool, report, version):
    assert run(monkeypatch, provider, tool, EXACT + STALE, report) == 1
    captured = capsys.readouterr()
    receipt = json.loads(captured.out)
    assert receipt["version"] == version and not receipt["ok"] and receipt["repair"]["requests"] == 0
    assert receipt["apply"] == dict(changed=[], unchanged=[], failed=["bad.txt"], rejected_repairs=[],
                                    preflight_failed=True)
    assert "bad.txt hunk 1" in captured.err and not provider.merges
    if version == 2:
        assert receipt["errors"] == [{"reason": "preflight_failed"}, {"path": "bad.txt", "reason": "local_mismatch"}]
        assert [(d["path"], d["status"]) for d in receipt["hunks"]] == [("good.txt", "matched"), ("bad.txt", "pending")]


def test_refusal_names_the_hunk_that_does_not_fit(monkeypatch, provider, capsys):
    lines = [f"line {i}" for i in range(40)]
    Path("good.txt").write_text("\n".join(lines) + "\n")
    # The first hunk has a stale context line, but its changed line is unique.
    diff = ("--- a/good.txt\n+++ b/good.txt\n@@ -3,3 +3,3 @@\n stale\n-line 3\n+LINE 3\n line 4\n"
            "@@ -20,3 +20,3 @@\n line 19\n-line twenty\n+LINE 20\n line 21\n")
    assert run(monkeypatch, provider, "apply", diff) == 1
    assert "good.txt hunk 2: a line to remove differs at line 21 (deletion_mismatch)." in capsys.readouterr().out
    section = "--- a/good.txt\n+++ b/good.txt\n@@ -1 +1 @@\n-line 0\n+LINE 0\n" + STALE.replace("bad.txt", "good.txt")
    assert run(monkeypatch, provider, "apply", section) == 1
    assert "good.txt section 2 hunk 1: " in capsys.readouterr().out


@pytest.mark.parametrize("diff,expected", [
    (EXACT.replace("good", "absent"), "absent.txt hunk 1: the file does not exist (missing_file)."),
    ("--- /dev/null\n+++ b/good.txt\n@@ -0,0 +1 @@\n+other\n",
     "good.txt: Cannot create a file over different existing content."),
    ("good.txt\n<<<<<<< SEARCH\nabsent\n=======\nnew\n>>>>>>> REPLACE\n",
     "good.txt: a SEARCH block does not match exactly one place (search_mismatch)."),
    ("not a patch", "No file patches found in diff."),
])
def test_refusals_a_model_cannot_help_do_not_offer_one(monkeypatch, provider, capsys, diff, expected):
    assert run(monkeypatch, provider, "apply", diff) == 1
    out = capsys.readouterr().out
    assert expected in out and "--repair" not in out
    assert texts() == ("old\n", "current\n")


def test_refusal_prefers_an_answer_that_costs_nothing(monkeypatch, provider, capsys):
    source = "def area(w, h):\n    return w * h\n\n\ndef volume(w, h, d):\n    return w * h * d\n"
    diff = ("--- a/good.txt\n+++ b/good.txt\n@@ -1,6 +1,6 @@\n def area(w, h):\n-    return w * h\n+    return h * w\n"
            " \n \n def volume(w, h, d):\n     return w * h * d\n")
    Path("good.txt").write_text(source)
    assert run(monkeypatch, provider, "apply", diff) == 0
    assert run(monkeypatch, provider, "apply", diff) == 1
    out = capsys.readouterr().out
    assert "The patch is already applied." in out and "--repair" not in out


# Only the first context line is stale, next to lines that each occur once.
ANCHORED = """--- a/good.txt
+++ b/good.txt
@@ -18,6 +18,7 @@
 }
 prepare_the_context()
 before()
+new_step()
 after()
 release_the_context()
 restore_the_defaults()
@@ -24,3 +25,3 @@
-go
+begin
 and
-end
+finish
"""
CONTEXT = "use_current_settings()\nprepare_the_context()\nbefore()\n{}after()\nrelease_the_context()\nrestore_the_defaults()\n"


@TOOLS
def test_refusal_offers_anchored_matching_before_a_model(monkeypatch, provider, capsys, tool):
    Path("good.txt").write_text(CONTEXT.format("") + "go\nand\nend\n")
    expected = CONTEXT.format("new_step()\n") + "begin\nand\nfinish\n"
    assert run(monkeypatch, provider, tool, ANCHORED) == 1
    out = capsys.readouterr().out
    assert "It fits with anchored matching, which needs no model." in out and "--repair" not in out
    if tool == "generate":
        assert run_printed(monkeypatch, out, "It fits with anchored matching")[1] == 0
    else:
        assert run(monkeypatch, provider, tool, ANCHORED, "--anchored-context") == 0
    assert Path("good.txt").read_text() == expected and not provider.merges


def test_generation_accepts_anchored_context_without_a_model(monkeypatch, provider):
    Path("good.txt").write_text(CONTEXT.format("") + "go\nand\nend\n")
    assert run(monkeypatch, provider, "generate", ANCHORED, "--anchored-context") == 0
    assert "new_step()" in Path("good.txt").read_text() and not provider.merges


def test_changed_or_unselected_inputs_are_refused(monkeypatch, provider, capsys):
    """The model saw a snapshot. Never apply its edit to anything else."""
    generate = core.call_llm_for_diff

    def race(*args, **kwargs):
        reply = generate(*args, **kwargs)
        Path("good.txt").write_text("before\nold\n")
        return reply

    with monkeypatch.context() as patch:
        patch.setattr(core, "call_llm_for_diff", race)
        assert run(patch, provider, "generate", EXACT, "--diagnostics") == 1
    captured = capsys.readouterr()
    assert {"path": "good.txt", "reason": "stale_write"} in json.loads(captured.out)["errors"]
    assert "good.txt: File changed since the prompt was prepared." in captured.err
    # The proposal was paid for. Show how to find out whether it still fits.
    command, status = run_printed(monkeypatch, captured.err, "To check it against the current files")
    assert command == ["patchling-apply", "--check", "--smart-match", "diff.patch"] and status == 0
    assert "Patch matches locally. No files written." in capsys.readouterr().out
    Path("other.txt").write_text("old\n")
    assert run(monkeypatch, provider, "generate", EXACT.replace("good", "other")) == 1
    out = capsys.readouterr().out
    # Keep this one for review only. Do not suggest a command that ignores the selection.
    assert "outside the selected inputs" in out and "Saved the proposal to diff-2.patch." in out
    assert "patchling-apply" not in out
    assert Path("good.txt").read_text() == "before\nold\n" and Path("other.txt").read_text() == "old\n"
    assert not provider.merges


def test_proposal_for_a_missing_file_is_kept(monkeypatch, provider, capsys):
    """Do not ask a model to merge into a file that is not there."""
    assert run(monkeypatch, provider, "generate", EXACT.replace("good", "src/good") + STALE) == 1
    out = capsys.readouterr().out
    assert "src/good.txt hunk 1: the file does not exist (missing_file)." in out and "--repair" not in out
    assert "Correct the path in the patch, then run patchling-apply diff.patch." in out
    Path("diff.patch").write_text(Path("diff.patch").read_text().replace("src/", "").partition("--- a/bad.txt")[0])
    assert run_printed(monkeypatch, out, "Correct the path")[1] == 0
    assert texts() == ("new\n", "current\n") and not provider.merges
    assert run(monkeypatch, provider, "generate", EXACT.replace("good", "src/good"), "--anchored-context") == 1
    assert "then run patchling-apply --anchored-context diff-2.patch." in capsys.readouterr().out
    assert run(monkeypatch, provider, "apply", EXACT.replace("good", "src/good")) == 1
    assert "Correct the path in the patch or --project-dir, then run the command again." in capsys.readouterr().out


def test_failed_write_restores_the_finished_files(monkeypatch, provider, capsys):
    write = Path.write_bytes

    def full(path, data):
        if path.name == "bad.txt" and data != b"current\n":
            raise OSError("disk full")
        return write(path, data)

    monkeypatch.setattr(Path, "write_bytes", full)
    diff = EXACT + "--- a/bad.txt\n+++ b/bad.txt\n@@ -1 +1 @@\n-current\n+new\n"
    assert run(monkeypatch, provider, "apply", diff) == 1
    assert "Local application failed. disk full" in capsys.readouterr().out
    assert texts() == ("old\n", "current\n")


@pytest.mark.parametrize("tool,flags,named", [
    ("apply", ["--model", "chosen"], "--model only applies"),
    ("apply", ["--openai", "--max_tokens", "9"], "--max_tokens and --openai only apply"),
    ("apply", ["--reasoning-effort", "low"], "--reasoning-effort only applies"),
    ("generate", ["--applymodel", "chosen"], "--applymodel only applies"),
    ("apply", [], "PATCHLING_SMARTAPPLY_MODEL only applies"),
    ("generate", [], "PATCHLING_SMARTAPPLY_MODEL only applies"),
])
def test_repair_settings_alone_neither_spend_money_nor_go_unmentioned(
    monkeypatch, provider, capsys, tool, flags, named,
):
    if not flags:
        monkeypatch.setenv("PATCHLING_SMARTAPPLY_MODEL", "chosen")
    assert run(monkeypatch, provider, tool, EXACT, *flags) == 0
    assert f"{named} to model repairs, which are off. Use --repair to allow them." in capsys.readouterr().out
    assert texts() == ("new\n", "current\n") and not provider.merges


@pytest.mark.parametrize("flags,model", [(["--model", "chosen"], "chosen"), ([], "configured")])
def test_repair_uses_the_chosen_model_without_a_notice(monkeypatch, provider, capsys, flags, model):
    monkeypatch.setenv("PATCHLING_SMARTAPPLY_MODEL", "configured")
    assert run(monkeypatch, provider, "apply", STALE, "--repair", *flags) == 0
    assert [merge["model"] for merge in provider.merges] == [model]
    assert "which are off" not in capsys.readouterr().out
    assert run(monkeypatch, provider, "apply", EXACT, "--check") == 0
    assert "which are off" not in capsys.readouterr().out


@pytest.mark.parametrize("tool,flags,message", [
    ("apply", ["--repair", "--check"], "--repair cannot be combined with --check."),
    ("apply", ["--repair", "--local-only"], "--repair cannot be combined with --local-only."),
    ("apply", ["--repair", "--dumb"], "--repair cannot be combined with --dumb."),
    ("apply", ["--repair", "--model-first"], "--repair cannot be combined with --model-first."),
    ("generate", ["--repair", "--model-first"], "--repair cannot be combined with --model-first."),
    ("generate", ["--local-first", "--model-first"], "not allowed with argument"),
    ("apply", ["--model-first", "--local-only"], "not allowed with argument"),
    ("apply", ["--model-first", "--smart-match"], "--smart-match requires --check or --local-only."),
    ("generate", ["--repair", "--recovery-dir", "../run"], "Use --repair-pending"),
    ("generate", ["--model-first", "--recovery-dir", "../run"], "They always match locally first."),
    ("apply", ["--dumb", "--apply-json"], "Use --repair instead of --dumb"),
])
def test_conflicting_merge_modes_stop_before_any_request(monkeypatch, provider, capsys, tool, flags, message):
    with pytest.raises(SystemExit) as stopped:
        run(monkeypatch, provider, tool, EXACT, *flags)
    assert stopped.value.code == 2 and message in capsys.readouterr().err
    assert not provider.generations and not provider.merges


@pytest.mark.parametrize("flag", ["--repair", "--local-first", "--model-first", "--anchored-context"])
def test_merge_options_need_apply(monkeypatch, provider, capsys, flag):
    monkeypatch.setattr(sys, "argv", ["patchling", "edit", "good.txt", "--call", flag])
    with pytest.raises(SystemExit):
        core.main()
    assert f"{flag} requires --apply." in capsys.readouterr().err


@TOOLS
def test_recovery_still_stages_without_a_request(monkeypatch, provider, capsys, tool):
    saved = str(Path.cwd().parent / f"run-{tool}-{id(provider)}")
    author = ["--model", "author"] if tool == "generate" else []
    assert run(monkeypatch, provider, tool, EXACT + STALE, "--recovery-dir", saved, *author) == 1
    assert texts() == ("new\n", "current\n") and not provider.merges


@pytest.mark.parametrize("correction,status", [
    (EXACT.replace("old", "new").replace("+new", "+valid"), 0),
    (STALE.replace("bad", "good"), 1),
])
@pytest.mark.parametrize("flags", [[], ["--repair"]])
def test_a_correction_is_merged_locally(monkeypatch, provider, capsys, flags, correction, status):
    replies = iter([EXACT, correction])
    monkeypatch.setattr(core, "call_llm_for_diff", lambda *a, **k: ("", next(replies), 1, 1, 2))
    check = "from pathlib import Path\nraise SystemExit(Path('good.txt').read_text() != 'valid\\n')"
    assert run(monkeypatch, provider, "generate", EXACT, "--model", "author", "--corrections", "1",
               "--validate", json.dumps([sys.executable, "-c", check]), *flags) == status
    assert texts() == ("new\n" if status else "valid\n", "current\n")
    assert not provider.merges and "To let a model repair" not in capsys.readouterr().out


REPEATED = "--- a/bad.txt\n+++ b/bad.txt\n@@ -1 +1,2 @@\n current\n+added\n"


@TOOLS
@pytest.mark.parametrize("flags", [(), ("--repair",), ("--model-first",), ("--anchored-context",)])
def test_a_repeated_insertion_is_refused_without_a_request(monkeypatch, provider, capsys, tool, flags):
    Path("bad.txt").write_text("current\nadded\nend\n")
    assert run(monkeypatch, provider, tool, REPEATED, *flags) == 1
    assert Path("bad.txt").read_text() == "current\nadded\nend\n"
    assert not provider.merges
    out = capsys.readouterr().out
    assert "bad.txt" in out and "already" in out and "--repair" not in out


@pytest.mark.parametrize("flags", [("--check",), ("--local-only",), ("--local-only", "--smart-match"), ("--dumb",),
                                   ("--check", "--smart-match")])
def test_every_local_mode_refuses_a_repeated_insertion(monkeypatch, provider, capsys, flags):
    Path("bad.txt").write_text("current\nadded\nend\n")
    assert run(monkeypatch, provider, "apply", REPEATED, *flags) == 1
    assert Path("bad.txt").read_text() == "current\nadded\nend\n"
    assert not provider.merges
    assert "bad.txt: The added lines may already be there. No files written." in capsys.readouterr().out


@TOOLS
def test_a_cut_off_proposal_writes_nothing(monkeypatch, provider, capsys, tool):
    Path("bad.txt").write_text("a\nb\nc\nd\n")
    # Both commands find the edits, but the last hunk lacks two added rows and one old row.
    cut = EXACT + "--- a/bad.txt\n+++ b/bad.txt\n@@ -1,4 +1,5 @@\n a\n-b\n-c\n+B\n"
    if tool == "generate":
        # The closing fence of the fake reply vouches for the end.
        monkeypatch.setattr(core, "generate_diff", lambda *args, **kwargs: cut)
    assert run(monkeypatch, provider, tool, cut) == 1
    assert texts() == ("old\n", "a\nb\nc\nd\n")
    assert not provider.merges and "cut off" in capsys.readouterr().out
