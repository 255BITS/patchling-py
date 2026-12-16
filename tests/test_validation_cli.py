"""A validator runs only after application. Its output is data, never argv."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from patchling import core, gptpatch
from patchling._completion import completion


def patch(old, new):
    return f"--- a/task\n+++ b/task\n@@ -1 +1 @@\n-{old}\n+{new}\n"


def validator(code):
    return ["--validate", json.dumps([sys.executable, "-c", code])]


@pytest.fixture(autouse=True)
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "trust"))
    monkeypatch.setenv("OPENAI_API_KEY", "SENTINEL_openai")
    monkeypatch.setenv("NANOGPT_API_KEY", "SENTINEL_nano")
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "SENTINEL_patchling")
    monkeypatch.setenv("PATCHLING_SMARTAPPLY_API_KEY", "SENTINEL_merge")
    monkeypatch.setattr(core, "OpenAI", lambda **opts: pytest.fail("Unexpected provider call"))
    Path("task").write_text("old\n")


def apply(monkeypatch, capsys, *flags, source=None, code=0):
    args = ["patchling-apply", "--diagnostics", "--nobeep", *flags]
    if "--resume" not in flags:
        args.extend(["--diff", source or patch("old", "edited")])
    monkeypatch.setattr(sys, "argv", args)
    status = gptpatch.main()
    out, err = capsys.readouterr()
    report = json.loads(out)
    assert status == code, (report, err)
    assert "SENTINEL" not in out
    return report


@pytest.mark.parametrize("status,command", [
    ("passed", validator("print('ok')")),
    ("launch_failed", ["--validate", '["./missing-executable"]']),
    ("nonzero_exit", validator("print('SENTINEL_failure'); raise SystemExit(9)")),
    ("timeout", [*validator("import time;time.sleep(30)"), "--validation-timeout", "0.1"]),
])
def test_validation_result_separate_from_apply(monkeypatch, capsys, status, command):
    result = apply(monkeypatch, capsys, "--local-only", *command, code=int(status != "passed"))
    assert result["ok"] == (status == "passed")
    assert result["apply"]["changed"] == ["task"]
    assert result["apply"]["failed"] == [] and result["repair"]["requests"] == 0
    assert Path("task").read_text() == "edited\n"
    checked, = result["validation"]
    assert checked["status"] == status
    if status == "nonzero_exit":
        assert checked["exit_code"] == 9


def test_validator_sees_assembled_files_in_chosen_directory_exactly_once(monkeypatch, capsys):
    Path("checks").mkdir()
    code = """
import sys, os
from pathlib import Path
assert Path("../task").read_text() == "edited\\n"
assert Path("../other").read_text() == "created\\n"
assert sys.argv[1] == "$(touch shell-injection)"
assert not any("API_KEY" in k for k in os.environ)
with open("count", "a") as f:
    f.write("x")
print("x"*500000)
"""
    argv = json.dumps([sys.executable, "-c", code, "$(touch shell-injection)"])
    flags = ["--validate", argv, "--validation-output-limit", "64", "--validation-cwd", "checks"]
    diff = patch("old", "edited") + "--- /dev/null\n+++ b/other\n@@ -0,0 +1 @@\n+created\n"
    report = apply(monkeypatch, capsys, "--recovery-dir", "run", *flags, source=diff)
    again = apply(monkeypatch, capsys, "--resume", "run", "--local-only", *flags)
    assert again["validation"] == report["validation"]
    check, = report["validation"]
    assert check["output_bytes"] == 64 and check["truncated"]
    assert not Path("checks/shell-injection").exists()
    assert Path("checks/count").read_text() == "x"


def test_partial_apply_never_validates(monkeypatch, capsys):
    result = apply(monkeypatch, capsys, "--recovery-dir", "run",
                   *validator("open('ran', 'w').close()"), source=patch("stale", "new"), code=1)
    assert not Path("ran").exists() and "validation" not in result
    assert result["apply"]["failed"] == ["task"]


@pytest.mark.parametrize("invalid", [
    ["--validate", "echo hello"], ["--validate", "[]"], ["--validate", '["", "ok"]'],
    ["--validate", '["python", null]'], ["--validation-timeout", "10"],
    ["--validate", '["run"]', "--validation-timeout", "nan"],
    ["--validate", '["run"]', "--validation-output-limit", "0"],
    ["--validate", '["run"]', "--validation-output-limit", "65537"],
    ["--corrections", "1"], ["--corrections", "2", "--validate", '["run"]'],
    ["--openai", "--corrections", "1", "--validate", '["run"]'],
    ["--openai", "--recovery-dir", "run"],
    ["--model", "openai/gpt-6-luna", "--recovery-dir", "run"],
])
def test_invalid_generation_options_stop_before_requests(monkeypatch, invalid):
    monkeypatch.setattr(sys, "argv", ["patchling", "edit", "task", "--apply", *invalid])
    with pytest.raises(SystemExit) as failure:
        core.main()
    assert failure.value.code == 2


@pytest.mark.parametrize("options", [
    ["--check", "--recovery-dir", "run"], ["--check", "--diagnostic-excerpts", "log"],
    ["--check", *validator("pass")], ["--check", "--repair-pending"],
    ["--local-only", "--repair-pending", "--recovery-dir", "run"],
    ["--repair-pending"],
])
def test_offline_never_falls_back(monkeypatch, options):
    monkeypatch.setattr(sys, "argv", ["patchling-apply", "--diff", patch("old", "new"), *options])
    with pytest.raises(SystemExit):
        gptpatch.main()
    assert sorted(Path(".").iterdir()) == [Path("task")]


@pytest.mark.parametrize("openai", [True, False])
@pytest.mark.parametrize("resolution", ["passed", "repeated_failure", "budget_exhausted",
                                         "default", "empty", "same_patch", "generation_failed"])
def test_budgeted_correction_uses_only_author_and_bounded_diagnostic(
        monkeypatch, capsys, openai, resolution, fake_tiktoken):
    calls = []
    first = patch("old", "incorrect")
    second = patch("incorrect", "correct")
    if resolution == "same_patch":
        second = first
    if resolution == "empty":
        second = ""

    def client(**options):
        def create(**request):
            calls.append((options, request))
            if resolution == "generation_failed" and len(calls) == 2:
                raise RuntimeError("SENTINEL_provider_error")
            body = first if len(calls) == 1 else second
            text = chr(96) * 3 + "diff\n" + body + chr(96) * 3
            return completion(text, dict(prompt_tokens=12, completion_tokens=4), "stop")

        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    monkeypatch.setattr(core, "OpenAI", client)
    script = f"""
from pathlib import Path
content = Path("task").read_text().strip()
with open("runs","a") as f:
    f.write(content + "\\n")
if content == "correct" and {resolution == 'passed'!r}:
    raise SystemExit(0)
print("compile error" + (content if {resolution == 'budget_exhausted'!r} else "") + "."*256 + "SENTINEL_end")
raise SystemExit(1)
"""
    flags = ["--openai"] if openai else []
    if resolution != "default":
        flags.extend(["--corrections", "1"])
    model = "gpt-6.3-astra" if openai else "vendor/author"
    monkeypatch.setattr(sys, "argv", [
        "patchling", "edit", "task", "--apply", "--diagnostics", "--recovery-dir", "run",
        "--model", model, "--applymodel", "gpt-6-luna", "--apply-reasoning-effort", "none",
        "--reasoning-effort", "xhigh", "--generation-timeout", "120", "--max_tokens", "800",
        "--temperature", "0.25", "--validation-output-limit", "40", *validator(script),
        "--nobeep", *flags,
    ])
    status = core.main()
    out, err = capsys.readouterr()
    report = json.loads(out)
    assert "SENTINEL" not in out
    assert status == int(resolution != "passed"), (report, err)
    assert report["apply"]["changed"] == ["task"]
    assert report["generation"]["total_tokens"] == 16 and report["repair"]["requests"] == 0
    assert len(calls) == (1 if resolution == "default" else 2)
    for options, request in calls:
        assert options["api_key"] == ("SENTINEL_openai" if openai else "SENTINEL_patchling")
        assert options["base_url"] == (core._OPENAI_URL if openai else core.DEFAULT_BASE_URL)
        assert request["model"] == model and request["reasoning_effort"] == "xhigh"
        assert request["timeout"] == 120
        if openai:
            assert request["extra_body"]["max_completion_tokens"] == 800
        else:
            assert request["max_tokens"] == 800 and request["temperature"] == 0.25
    if len(calls) > 1:
        message = calls[1][1]["messages"][-1]["content"]
        assert "compile error" in message and "SENTINEL_end" not in message
        assert first in message and "Content:\nincorrect" in message
    if resolution in ("passed", "repeated_failure", "budget_exhausted"):
        assert report["correction"]["total_tokens"] == 16
        assert report["correction"]["apply"]["changed"] == ["task"]
        assert Path("runs").read_text() == "incorrect\ncorrect\n"
        assert Path("run/proposal.patch").read_text() == first
        assert Path("run/correction.patch").read_text() == second
        if resolution != "passed":
            assert report["correction"]["stop"] == resolution
    else:
        assert Path("runs").read_text() == "incorrect\n"
        assert Path("task").read_text() == "incorrect\n"


@pytest.mark.parametrize("checkpoint", [True, False])
def test_changed_source_during_validation_never_sent_for_correction(monkeypatch, capsys, checkpoint):
    calls = []

    def generate(*args, **kwargs):
        calls.append(args)
        return "", patch("old", "generated"), 1, 2, 3

    monkeypatch.setattr(core, "call_llm_for_diff", generate)
    flags = ["--recovery-dir", "run"] if checkpoint else ["--local-first"]
    command = "from pathlib import Path\nPath('task').write_text('concurrent edit')\nraise SystemExit(1)"
    monkeypatch.setattr(sys, "argv", [
        "patchling", "edit", "task", "--apply", "--diagnostics", "--corrections", "1", *flags,
        *validator(command),
    ])
    assert core.main() == 1
    receipt = json.loads(capsys.readouterr().out)
    assert len(calls) == 1 and "correction" not in receipt
    assert receipt["errors"] == [{"reason": "stale_write"}]
    assert receipt["apply"]["changed"] == ["task"] and receipt["validation"][0]["status"] == "nonzero_exit"
    assert Path("task").read_text() == "concurrent edit"


@pytest.mark.parametrize("background", [False, True])
def test_one_corrective_submission_uses_original_transport(monkeypatch, capsys, background, fake_tiktoken):
    calls = []

    def generate(**request):
        calls.append(request)
        body = patch("old", "invalid") if len(calls) == 1 else patch("invalid", "valid")
        text = chr(96) * 3 + "diff\n" + body + chr(96) * 3
        return completion(text, {"prompt_tokens": 8, "completion_tokens": 2}, "stop")

    if background:
        flags = ["--openai-background", "--openai-completion-window", "2h", "--recovery-dir", "run"]
        monkeypatch.setattr(core._background, "generate", generate)
    else:
        flags = ["--local-first"]
        monkeypatch.setattr(core, "call_llm", generate)
    command = "from pathlib import Path\nraise SystemExit(Path('task').read_text().strip() != 'valid')"
    monkeypatch.setattr(sys, "argv", [
        "patchling", "change", "task", "--apply", "--diagnostics", "--openai", "--model", "gpt-6.3-astra",
        "--reasoning-effort", "xhigh", "--corrections", "1", *flags, *validator(command),
    ])
    status = core.main()
    out, err = capsys.readouterr()
    report = json.loads(out)
    assert status == 0, (report, err)
    assert len(calls) == 2
    assert [v["status"] for v in report["validation"]] == ["nonzero_exit", "passed"]
    assert report["repair"]["requests"] == 0 and report["correction"]["total_tokens"] == 10
    if background:
        assert all(request["completion_window"] == "2h" for request in calls)
        assert report["recovery"]["generation_tokens"] == 20
    else:
        assert calls[1]["max_retries"] == 0 and calls[1]["_single_request"]
    assert all(request["model"] == "gpt-6.3-astra" and request["reasoning_effort"] == "xhigh"
               for request in calls)
