"""`api_key=""` is the supported local mode of smartapply, even with a key configured."""

import asyncio
import json
from pathlib import Path

import pytest

from patchling import SmartApplyError, apply_anchored, asmartapply, core, smartapply, smartapply_detailed

FILES = {"a.txt": "one\ntwo\nthree\n", "b.txt": "old\n"}
SLOPPY = "--- a/a.txt\n+++ b/a.txt\n@@ -70,9 +70,9 @@\n ONE\n-two\n+2\n three\n"
UNMATCHED = "--- a/b.txt\n+++ b/b.txt\n@@ -1 +1 @@\n-something else\n+new\n"
UPDATED = {"a.txt": "one\n2\nthree\n", "b.txt": "old\n"}


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "configured")
    monkeypatch.setattr(core, "_lazy", lambda name: lambda **options: pytest.fail("A client was created"))


def test_empty_key_recovers_sloppy_context_locally():
    files = dict(FILES)
    assert smartapply(SLOPPY, files, api_key="") == UPDATED
    assert asyncio.run(asmartapply(SLOPPY, files, api_key="")) == UPDATED
    assert files == FILES


def test_empty_key_raises_instead_of_calling_a_model():
    for call in (
        lambda: smartapply(SLOPPY + UNMATCHED, FILES, api_key=""),
        lambda: asyncio.run(asmartapply(SLOPPY + UNMATCHED, FILES, api_key="")),
    ):
        with pytest.raises(ValueError, match="PATCHLING_LLM_API_KEY"):
            call()
    result = smartapply_detailed(SLOPPY + UNMATCHED, FILES, api_key="")
    assert result.files == UPDATED
    assert [(r.path, r.status) for r in result.results] == [("a.txt", "adapted"), ("b.txt", "failed")]


def test_readme_warns_that_smartapply_can_edit_another_function():
    source = "def charge(user):\n    limit = 5\n\ndef refund(order):\n    enabled = True\n    send(order)\n"
    diff = (
        "--- a/a.py\n+++ b/a.py\n@@ -1,3 +1,3 @@\n def charge(user):\n"
        "-    enabled = True\n+    enabled = False\n     bill(user)\n"
    )
    with pytest.raises(ValueError):
        apply_anchored(diff, {"a.py": source})
    refused = smartapply_detailed(diff, {"a.py": source}, api_key="")
    assert refused.results[0].status == "failed"
    assert refused.files == {"a.py": source}
    # The file does not show that this context belongs elsewhere.
    result = smartapply_detailed(diff.replace("def charge(", "def pay("), {"a.py": source}, api_key="")
    assert result.results[0].status == "adapted"
    assert result.files["a.py"] == source.replace("True", "False")
    assert "another function" in (Path(__file__).parents[1] / "README.md").read_text(encoding="utf-8")


HEADER = "--- a/f.js\n+++ b/f.js\n"


@pytest.mark.parametrize("original, diff, expected", [
    pytest.param("class A {\n  die() {\n    this.dead = true;\n  }\n}\n",
                 HEADER + "@@ -3,3 +3,4 @@\n     this.dead = true;\n   }; // end\n+  hop() {}\n }\n", "no_match", id="insertion-below-changed-row"),
    pytest.param("let speed = 1;\nlet lives = 3;\nfunction jump() {\n  hero.y -= 2;\n}\n",
                 HEADER + "@@ -2,3 +2,4 @@\n let lives = 4; // three\n+let score = 0;\n function jump() {\n   hero.y -= 2;\n",
                 "let speed = 1;\nlet lives = 3;\nlet score = 0;\nfunction jump() {\n  hero.y -= 2;\n}\n", id="insertion-above-same-row"),
    pytest.param("fn f() {\n    g();\n}\n// one\n// two\n// three\n// four\n// five\n// six\n// seven\n// eight\n// nine\n// ten\n// old\n",
                 HEADER + "@@ -2,4 +2,4 @@\n     g();\n }\n \n-// old\n+// new\n", "fn f() {\n    g();\n}\n// one\n// two\n// three\n// four\n// five\n// six\n// seven\n// eight\n// nine\n// ten\n// new\n", id="top-level"),
    pytest.param("x\na\ny\nx\na\ny\nx\na\ny\n", HEADER + "@@ -4,3 +4,3 @@\n x\n-a\n+b\n y\n@@ -1,3 +1,3 @@\n x\n-a\n+c\n y\n", "no_match", id="out-of-order"),
    pytest.param("a\n", "`f.js`\n```diff\n@@ -1 +1 @@\n-a\n+b\n```\n", "b\n", id="hunk-below-a-path"),
    pytest.param("a\n", "```diff\n@@ -1 +1 @@\n-a\n+b\n```\n", "invalid_patch", id="hunk-without-a-path"),
    pytest.param("a\r\nb\r\n", "diff --git a/f.js b/f.js\nindex 1234567..89abcde 100644\n" + HEADER + "@@ -1,2 +1,3 @@\n a\n+added\n b\n",
                 "a\r\nadded\r\nb\r\n", id="crlf-file"),
])
def test_local_only_places_or_refuses(original, diff, expected):
    if expected.replace("_", "").isalpha():
        with pytest.raises(Exception) as refused:
            smartapply(diff, {"f.js": original}, local_only=True)
        assert refused.value.code == expected
    else:
        assert smartapply(diff, {"f.js": original}, local_only=True) == {"f.js": expected}


CONTRACT = json.loads((Path(__file__).parent / "fixtures" / "executor-contract.json").read_text(encoding="utf-8"))["cases"]


def _shared(case):
    return "strict" in case and (case["rule"] in ("P18", "P19", "P20") or case["rule"] == "M9" and "files" in case["strict"])


@pytest.mark.parametrize("case", filter(_shared, CONTRACT), ids=lambda case: case["id"])
def test_paths_above_hunks_edits_beside_a_patch_and_blank_rows_past_the_end(case):
    if case["strict"].get("refused"):
        with pytest.raises(SmartApplyError):
            smartapply(case["diff"], case["original"], local_only=True)
    else:
        assert smartapply(case["diff"], case["original"], local_only=True) == case["strict"]["files"]


@pytest.mark.parametrize("reply", [
    pytest.param("In `g.js`:\n```\nHUNK```\n", id="plain-fence"),
    pytest.param("Changes to `g.js`:\n```js\n--- a/g.js\n+++ b/g.js\nHUNK```\n", id="js-fence"),
    pytest.param("```diff\n--- a/g.js\n+++ b/g.js\nHUNK```\n\nThe test printed:\n\n```\n- Expected\n+ Received\n```\n", id="test-output"),
])
def test_an_edit_in_a_plain_fence_and_test_output(reply):
    source = {"f.js": "a\n", "g.js": "a\n"}
    reply = reply.replace("HUNK", "@@ -1 +1 @@\n-a\n+x\n")
    assert smartapply(reply, source, local_only=True) == {"f.js": "a\n", "g.js": "x\n"}
