"""Offline contract tests for the opt-in direct OpenAI relevance transport."""

import asyncio
import json
import sys

import httpx
import pytest

from patchling import afilter_relevant, filter_relevant
from patchling.core import main, parse_arguments


def answer(value):
    return {"answers": [{"name": "relevant", "type": "predicate", "probability": value}],
            "usage": {"input_tokens": 34}}


def intercept(monkeypatch, respond):
    for name in ("Client", "AsyncClient"):
        client = getattr(httpx, name)
        monkeypatch.setattr(httpx, name, lambda cls=client: cls(transport=httpx.MockTransport(respond)))


@pytest.mark.parametrize("asynchronous", [False, True])
def test_transport_and_cache(monkeypatch, tmp_path, asynchronous):
    calls = []
    key = "direct-openai-token"
    monkeypatch.setenv("OPENAI_API_KEY", key)
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "other-provider")
    monkeypatch.setenv("PATCHLING_LLM_BASE_URL", "https://other.invalid/v1")
    monkeypatch.setenv("PATCHLING_FILTER_MODEL", "other-model")

    def respond(request):
        calls.append(request.url)
        assert str(request.url) == "https://api.openai.com/v1/decisions"
        assert request.method == "POST"
        assert request.headers["authorization"] == "Bearer " + key
        assert request.extensions["timeout"]["read"] == 11
        body = json.loads(request.content)
        assert key not in request.content.decode()
        assert set(body) == {"model", "input", "questions"}
        assert body["model"] == "gpt-6-luna"
        [question] = body["questions"]
        assert question["name"] == "relevant" and question["type"] == "predicate"
        [message] = body["input"]
        [content] = message["content"]
        assert message["role"] == "user" and content["type"] == "input_json"
        data = content["data"]
        assert data["task"] == "fix xyz" and "preview" in data
        assert data["contents"].startswith("xyz")
        return httpx.Response(200, json=answer(.1 if data["path"] == "yes.py" else .02))

    intercept(monkeypatch, respond)
    cache = tmp_path / "scores.json"
    files = {"yes.py": "xyz abc", "no.py": "xyz abc", "a.min.js": "skip"}

    def run(**kw):
        opts = dict(api="decisions", timeout=11, cache=cache, max_bytes=4, **kw)
        if asynchronous:
            return asyncio.run(afilter_relevant(files, "fix xyz", **opts))
        return filter_relevant(files, "fix xyz", **opts)

    result = run()
    assert result.errors == []
    assert result.files == {"yes.py": files["yes.py"]}
    assert result.billed_prompt_tokens == result.billed_tokens == 68
    assert result.billed_completion_tokens == 0
    assert result.decisions[0].to_dict()["probability"] == .1
    assert "probability" not in result.decisions[2].to_dict()
    assert key not in cache.read_text()
    monkeypatch.delenv("OPENAI_API_KEY")
    stricter = run(threshold=.5)
    assert stricter.files == {} and stricter.decisions[0].cached
    assert "0.5" in stricter.decisions[0].reason
    assert stricter.billed_tokens == 0
    assert run(threshold=0).files == {"yes.py": "xyz abc", "no.py": "xyz abc"}
    assert len(calls) == 2


@pytest.mark.parametrize("payload", [
    None, {}, {"answers": []}, {"answers": [{"name": "relevant", "type": "refusal"}]},
    {"answers": [{"type": "predicate", "name": "other", "probability": 0}]},
    {"answers": answer(0)["answers"] * 2},
    answer(False), answer("0.7"), answer(None), answer(-1), answer(1.01), answer(float("nan")),
])
def test_uncertain_answers_keep_file_without_caching(payload, tmp_path):
    args = dict(api="decisions", api_key="testing", cache=tmp_path / "cache")
    for _ in range(2):
        result = filter_relevant({"p": "body"}, "change", **args, call_llm=lambda **_: payload)
        assert list(result.files) == ["p"]
        assert len(result.failed_open) == 1
        assert result.failed_open[0].probability is None and not result.failed_open[0].cached
        if isinstance(payload, dict) and "usage" in payload:
            assert result.billed_tokens == 34


def test_separate_chat_and_decisions_records(tmp_path):
    opts = {"cache": tmp_path / "cache", "model": "gpt-6-luna", "api_key": "testing", "reasoning_effort": None}
    files = {"a": "body"}
    first = filter_relevant(files, "edit", api="decisions", **opts, call_llm=lambda **_: answer(0))
    assert first.files == {}
    second = filter_relevant(files, "edit", **opts, call_llm=lambda **_: "yes")
    assert second.files == files
    assert not second.decisions[0].cached and second.decisions[0].probability is None


def test_openai_key_cannot_come_from_nanogpt(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "nano")
    with pytest.raises(ValueError, match="OPENAI_API_KEY"):
        filter_relevant({"a": "x"}, "fix", api="decisions")


@pytest.mark.parametrize("status,count", [(307, 2), (403, 1), (503, 4)])
def test_no_redirects_and_bounded_retries(status, count, monkeypatch):
    seen = []

    def respond(request):
        seen.append(request.url.host)
        return httpx.Response(status, headers={"location": "https://other.invalid"})

    intercept(monkeypatch, respond)
    result = filter_relevant(
        {"a": "a", "b": "b"}, "check", api="decisions", api_key="test",
        max_attempts=2, concurrency=1, retry_backoff=0,
    )
    assert seen == ["api.openai.com"] * count
    assert len(result.failed_open) == 2
    assert result.rejected_status == (403 if status == 403 else None)


@pytest.mark.parametrize("options", [
    {"api": "unknown"}, {"threshold": .1}, {"api": "decisions", "base_url": "https://other.invalid"},
    *[{"api": "decisions", "threshold": v} for v in (True, -1, 1.1, float("nan"), "bad")],
    {"api": "decisions", "model": "other"}, {"api": "decisions", "reasoning_effort": "low"},
    {"api": "decisions", "max_output_tokens": 900},
])
def test_invalid_options(options):
    with pytest.raises(ValueError):
        filter_relevant({}, "change", **options)


@pytest.mark.parametrize("flags", [
    "--filter-api decisions --openai", "--filter-relevant --filter-api decisions",
    "--filter-relevant --openai --filter-api decisions --filter-model other",
    "--filter-relevant --openai --filter-api decisions --filter-reasoning-effort none",
    "--filter-relevant --openai --filter-api decisions --filter-threshold nan",
    "--filter-relevant --openai --filter-threshold 0",
])
def test_invalid_cli(monkeypatch, flags):
    monkeypatch.setattr(sys, "argv", ["patchling", "test", *flags.split()])
    with pytest.raises(SystemExit) as exc:
        parse_arguments()
    assert exc.value.code == 2


def test_cli_decision_threshold(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.txt").write_text("keep alpha")
    (tmp_path / "b.txt").write_text("omit beta")
    monkeypatch.setenv("OPENAI_API_KEY", "dummy")
    monkeypatch.setattr("patchling.core.shutil.which", lambda name: None)

    def respond(req):
        return httpx.Response(200, json=answer(.8 if b"alpha" in req.content else .4))

    intercept(monkeypatch, respond)
    monkeypatch.setattr(sys, "argv", [
        "patchling", "change", "a.txt", "b.txt", "--openai", "--nobeep",
        "--filter-relevant", "--filter-api", "decisions", "--filter-threshold", ".6",
        "--filter-decisions", "choices.json",
    ])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 0
    prompt = (tmp_path / "prompt.txt").read_text()
    assert "keep alpha" in prompt and "omit beta" not in prompt
    report = json.loads((tmp_path / "choices.json").read_text())
    assert report["files"] == ["a.txt"]
    assert sorted(d["probability"] for d in report["decisions"]) == [.4, .8]


def test_cli_filter_task_controls_decisions_and_cache_only(monkeypatch, tmp_path, fake_tiktoken):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", "dummy")
    monkeypatch.setattr("patchling.core.shutil.which", lambda name: None)
    (tmp_path / "road").write_text("crossing")
    tasks = []

    def respond(req):
        data = json.loads(req.content)["input"][0]["content"][0]["data"]
        tasks.append(data["task"])
        return httpx.Response(200, json=answer(.8))

    intercept(monkeypatch, respond)
    for goal, query in [("build-v1", "routes"), ("build-v2", "routes"), ("build-v2", "bridges")]:
        monkeypatch.setattr(sys, "argv", [
            "patchling", goal, "road", "--openai", "--nobeep", "--filter-relevant",
            "--filter-api", "decisions", "--filter-task", query, "--filter-cache", "cache",
        ])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 0
        prompt = tmp_path / "prompt.txt"
        text = prompt.read_text()
        assert goal in text and "crossing" in text and query not in text
        prompt.unlink()
    assert tasks == ["routes", "bridges"]


def test_cli_ranks_whole_sources_keeps_pins_and_reuses_raw_cache(monkeypatch, tmp_path, fake_tiktoken):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", "dummy")
    monkeypatch.setattr("patchling.core.shutil.which", lambda name: None)
    files = {"A": "aa", "B": "🌙", "C": "cc", "D": "d" * 50, "E": "ee", "F": "ff"}
    scores = {"A": .1, "B": .9, "C": .7, "D": .99, "E": .01, "F": .7}
    requests = []
    for name, text in files.items():
        (tmp_path / name).write_text(text, encoding="utf-8")

    def respond(req):
        path = json.loads(req.content)["input"][0]["content"][0]["data"]["path"]
        requests.append(path)
        return httpx.Response(200, json=answer(scores[path]))

    intercept(monkeypatch, respond)

    def run(*options):
        monkeypatch.setattr(sys, "argv", [
            "patchling", "change", *files, "--openai", "--nobeep", "--filter-relevant",
            "--filter-api", "decisions", "--filter-decisions", "report", "--filter-cache", "cache",
            *options,
        ])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 0
        prompt = tmp_path / "prompt.txt"
        text = prompt.read_text(encoding="utf-8")
        prompt.unlink()
        return json.loads((tmp_path / "report").read_text()), text

    def source(names):
        return "".join(f"File: {name}\nContent:\n{files[name]}\n" for name in names)

    limit = len(source("BCE").encode("utf-8"))
    opts = ["--filter-keep", "./E", "--filter-keep", "E", "--filter-budget-bytes"]
    # A short classifier preview cannot make the full source fit. A skip
    # never fills the cache, so the next run can still audit the raw score.
    local, text = run("--filter-skip-over-budget", "--filter-no-score-kept", *opts, str(limit))
    assert text.endswith(source("BCE"))
    assert sorted(requests) == list("ABCF")
    assert local["billed_tokens"] == 4 * 34
    assert local["decisions"][3]["skipped_reason"] == "budget"
    assert "probability" not in local["decisions"][3]
    local, text = run("--filter-no-score-kept", *opts, str(limit))
    assert local["files"] == list("BCE")
    assert text.endswith(source("BCE"))
    assert sorted(requests) == list("ABCDF")
    assert local["billed_tokens"] == 34
    assert sum(d["cached"] for d in local["decisions"]) == 4
    pin = local["decisions"][4]
    assert pin["path"] == "E" and pin["skipped_reason"] == "kept"
    assert pin["decision"] == "yes" and "probability" not in pin
    # Ordinary pins still get a score. An unscored pin never fills its cache.
    report, text = run(*opts, str(limit))
    assert report["files"] == list("BCE")
    assert text.endswith(source("BCE"))
    assert len(requests) == len(files)
    decisions = {d["path"]: d for d in report["decisions"]}
    assert decisions["E"]["probability"] == .01 and decisions["E"]["decision"] == "yes"
    assert "--filter-keep" in decisions["E"]["reason"]
    assert "--filter-budget-bytes" in decisions["D"]["reason"]
    assert decisions["D"]["decision"] == "no" and decisions["D"]["probability"] == .99
    # B fits by exactly one emoji. Lowering the limit by one byte makes
    # even this very high-scoring file ineligible, including on a warm cache.
    fit = len(source("BE").encode())
    exact, text = run("--filter-skip-over-budget", *opts, str(fit))
    assert text.endswith(source("BE")) and exact["decisions"][1]["cached"]
    tight, text = run("--filter-skip-over-budget", *opts, str(fit - 1))
    assert text.endswith(source("CE"))
    assert tight["decisions"][1]["skipped_reason"] == "budget"
    assert not tight["decisions"][1]["cached"]
    assert len(requests) == len(files)
    # A multibyte character makes the exact byte boundary matter.
    smaller, text = run(*opts, str(limit - 1))
    assert smaller["files"] == list("BE")
    assert text.endswith(source("BE"))
    original, text = run()
    assert original["files"] == list("ABCDF")
    assert text.endswith(source("ABCDF"))
    assert len(requests) == len(files)
    assert all(d["cached"] for d in original["decisions"])


@pytest.mark.parametrize("asynchronous", [False, True])
def test_skip_kept_previews_and_leave_cache_intact(monkeypatch, tmp_path, asynchronous):
    files = {"one": "long text", "two": "a", "three": "b"}
    paths = []

    def respond(req):
        paths.append(json.loads(req.content)["input"][0]["content"][0]["data"]["path"])
        return httpx.Response(200, json=answer(.01))

    intercept(monkeypatch, respond)

    def run(keep, excluded=None):
        opts = dict(api="decisions", api_key="test", cache=tmp_path / "cache", max_bytes=4,
                    keep_paths=keep, budget_exclusions=excluded, concurrency=1)
        if asynchronous:
            return asyncio.run(afilter_relevant(files, "change", **opts))
        return filter_relevant(files, "change", **opts)

    excluded = run(["three"], ["one"])
    assert [d.skipped_reason for d in excluded.decisions] == ["budget", None, "kept"]
    assert list(excluded.files) == ["three"]
    first = run(["one", "three"])
    assert paths == ["two"]
    assert list(first.files.items()) == [("one", "long text"), ("three", "b")]
    assert [d.skipped_reason for d in first.decisions] == ["kept", None, "kept"]
    assert not run(None).files
    assert paths == ["two", "one", "three"]
    # A prior cached no is still available when the pin is removed.
    held = run(files.keys())
    assert held.files == files and not held.billed_tokens
    assert all(d.skipped_reason == "kept" and not d.cached for d in held.decisions)
    assert not run(None).files and len(paths) == 3
