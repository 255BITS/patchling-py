"""local_only never asks a model, whatever key is configured."""

import asyncio

import pytest

from patchling import SmartApplyError, asmartapply, core, smartapply, smartapply_detailed, transform

FILES = {"a.py": "one = 1\ntwo = 2\n", "b.py": "x = 1\ny = 0\nx = 1\n"}


def edit(path, old, new):
    return f"--- a/{path}\n+++ b/{path}\n@@ -9,1 +9,1 @@\n-{old}\n+{new}\n"


FITS = edit("a.py", "one = 1", "one = 9")
STALE = edit("a.py", "three = 3", "three = 9")
TWICE = edit("b.py", "x = 1", "x = 9")


@pytest.fixture(autouse=True)
def no_requests(monkeypatch):
    def fail(*args, **kwargs):
        pytest.fail("a request")

    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "a configured key")
    for name in ("call_llm", "call_llm_for_apply_with_think_tool_available", "_model_repair", "_provider_key"):
        monkeypatch.setattr(core, name, fail)


def asynchronous(*args, **options):
    return asyncio.run(asmartapply(*args, **options))


@pytest.mark.parametrize("apply", [smartapply, asynchronous])
@pytest.mark.parametrize("anchored", [False, True])
def test_local_only_refuses_what_needs_a_model(apply, anchored):
    options = {"local_only": True, "anchored_context": anchored, "api_key": "key"}
    assert apply(FITS, FILES, **options) == {**FILES, "a.py": "one = 9\ntwo = 2\n"}
    with pytest.raises(SmartApplyError, match="a.py: cannot place hunk 1 without a model") as stale:
        apply(STALE, FILES, **options)
    assert (stale.value.code, stale.value.path) == ("no_match", "a.py")
    with pytest.raises(SmartApplyError) as twice:
        apply(TWICE, FILES, **options)
    assert (twice.value.code, twice.value.path) == ("ambiguous", "b.py")
    with pytest.raises(SmartApplyError) as first:
        apply(STALE + edit("b.py", "gone", "new"), FILES, **options)
    assert first.value.path == "a.py"


def test_local_only_keeps_the_other_files():
    result = smartapply_detailed(FITS + TWICE, FILES, local_only=True)
    assert result.files == {**FILES, "a.py": "one = 9\ntwo = 2\n"}
    assert [(r.path, r.status, r.code) for r in result.results] == [("a.py", "clean", None), ("b.py", "failed", "ambiguous")]


def test_local_only_does_not_edit_a_place_that_the_label_rules_out():
    with pytest.raises(SmartApplyError, match="label after @@") as error:
        smartapply("--- a/f\n+++ b/f\n@@ class A:\n-x = 1\n+x = 9\n", {"f": "one\nx = 1\nclass A:\ny = 2\n"}, local_only=True)
    assert error.value.code == "no_match"


@pytest.mark.parametrize("apply", [smartapply, asynchronous])
def test_local_only_refuses_a_header_without_its_closing_marks(apply):
    with pytest.raises(SmartApplyError) as error:
        apply("--- a/a.py\n+++ b/a.py\n@@ -1,1 +1,1\n-gone\n+new\n", FILES, local_only=True)
    assert (error.value.code, error.value.path) == ("no_match", "a.py")


def test_transform_can_generate_with_a_model_and_apply_without_one():
    replies = [STALE, FITS]

    def complete(**request):
        return {"choices": [{"message": {"content": "```diff\n" + replies.pop(0) + "```"}, "finish_reason": "stop"}]}

    result = transform(FILES, "edit", verify=lambda files: files["a.py"].startswith("one = 9"),
                       generate={"call_llm": complete}, apply={"local_only": True})
    assert result.verified
    assert "without a model" in result.log[0].error
