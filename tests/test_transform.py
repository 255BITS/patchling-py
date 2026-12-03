from types import SimpleNamespace

import pytest

from patchling import SmartApplyError, transform


@pytest.fixture
def prompts(monkeypatch, fake_tiktoken):
    seen = []

    def respond(**request):
        seen.append(request["messages"][1]["content"])
        n = len(seen)
        diff = f"--- a/n.json\n+++ b/n.json\n@@ -1 +1 @@\n-{n - 1}\n+{n}\n"
        message = SimpleNamespace(content=f"```diff\n{diff}```")
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    monkeypatch.setattr("patchling.core.call_llm", respond)
    return seen


@pytest.mark.parametrize(("target", "max_rounds", "verified", "rounds"),
                         [(1, 3, True, 1), (3, 3, True, 3), (4, 2, False, 2)])
def test_transform(target, max_rounds, verified, rounds, prompts):
    files = {"n.json": "0\n", "untouched": "keep"}
    goal = "Update the number"

    def verify(candidate):
        del candidate["untouched"]
        n = int(candidate["n.json"])
        if n != target:
            raise ValueError(f"got {n}, need {target}")

    result = transform(files, goal, verify=verify, max_rounds=max_rounds)
    assert result.verified is verified
    assert len(prompts) == len(result.log) == rounds
    assert result.files == {"n.json": f"{rounds}\n", "untouched": "keep"}
    assert files == {"n.json": "0\n", "untouched": "keep"}
    for index, entry in enumerate(result.log):
        n = index + 1
        assert entry.round == n
        assert f"+{n}\n" in entry.diff
        assert goal in prompts[index]
        assert f"File: n.json\nContent:\n{index}\n" in prompts[index]
        if index:
            assert result.log[index - 1].error in prompts[index]
        assert entry.error == (None if n == target else f"ValueError: got {n}, need {target}")


def test_apply_refusal_retries_from_last_applied_state(monkeypatch, prompts):
    import patchling.transforms as module

    apply = module.smartapply
    original = {"n.json": "1\n"}

    def refuse_first(diff, files, **options):
        if len(prompts) == 1:
            raise SmartApplyError("refused")
        return apply(diff, files, **options)

    monkeypatch.setattr(module, "smartapply", refuse_first)
    result = transform(original, "Update the number", verify=lambda f: f["n.json"] == "2\n")
    assert result.verified
    assert len(result.log) == 2
    assert "refused" in prompts[1]
    assert "File: n.json\nContent:\n1\n" in prompts[1]


@pytest.mark.parametrize("limit", [0, -1, 1.5, True])
def test_invalid_round_budget(limit):
    with pytest.raises(ValueError, match="positive integer"):
        transform({}, "goal", verify=lambda f: True, max_rounds=limit)


def test_non_callable_verifier():
    with pytest.raises(TypeError, match="verify"):
        transform({}, "goal", verify=False)


def test_provider_failure_propagates(monkeypatch, fake_tiktoken):
    calls = []

    def fail(**kwargs):
        calls.append(1)
        raise ConnectionError("provider offline")

    monkeypatch.setattr("patchling.core.call_llm", fail)
    with pytest.raises(ConnectionError, match="provider offline"):
        transform({}, "goal", verify=lambda f: True)
    assert len(calls) == 1
