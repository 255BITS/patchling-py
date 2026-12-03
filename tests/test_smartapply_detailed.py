from patchling import SmartApplyDetailedResult, SmartApplyFileResult, smartapply_detailed


def patch(path, hunk):
    return f"--- a/{path}\n+++ b/{path}\n{hunk}"


def test_mixed_outcomes_keep_successes_in_diff_order(monkeypatch):
    fuzzy = '@@ -1,2 +1,2 @@\n def f():\n-    print("old")\n+    print("new")'
    files = {
        "broken.py": "keep this\n",
        "model.py": "def f():\n    print('old')\n",
        "cfg": "real context\nvalue=1\n",
        "obsolete": "bye\n",
        "untouched": "keep\n",
    }
    before = dict(files)
    diff = "\n".join([
        patch("broken.py", fuzzy),
        patch("model.py", fuzzy),
        patch("cfg", "@@ -1,2 +1,2 @@\n stale context\n-value=1\n+value=2"),
        "--- /dev/null\n+++ b/created\n@@ -0,0 +1 @@\n+hello",
        "--- a/obsolete\n+++ /dev/null\n@@ -1 +0,0 @@\n-bye",
        patch("missing.py", fuzzy),
    ])

    def apply(path, *args, **kwargs):
        if path == "broken.py":
            raise RuntimeError("provider unavailable")
        if path == "missing.py":
            raise RuntimeError("out of quota")
        assert path == "model.py"
        return 'def f():\n    print("new")\n'

    monkeypatch.setattr("patchling.core.call_llm_for_apply_with_think_tool_available", apply)
    result = smartapply_detailed(diff, files)
    assert result == SmartApplyDetailedResult(
        files={
            "broken.py": "keep this\n",
            "model.py": 'def f():\n    print("new")\n',
            "cfg": "real context\nvalue=2\n",
            "created": "hello\n",
            "untouched": "keep\n",
        },
        results=[
            SmartApplyFileResult("broken.py", "failed", "provider unavailable"),
            SmartApplyFileResult("model.py", "llm"),
            SmartApplyFileResult("cfg", "adapted"),
            SmartApplyFileResult("created", "clean"),
            SmartApplyFileResult("obsolete", "deleted"),
            SmartApplyFileResult("missing.py", "failed", "out of quota"),
        ],
    )
    assert files == before


def test_no_parsed_files_returns_fresh_files_and_empty_results():
    files = {"a": "original"}
    result = smartapply_detailed("", files)
    assert result == SmartApplyDetailedResult(files, [])
    assert result.files is not files
