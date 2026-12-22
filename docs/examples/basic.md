# Basic examples

These examples run locally without a provider key.

## Search and replace

Put a relative path on a line by itself. Wrap paths containing spaces in backticks. `app/[id]/page.tsx` needs none. Each block updates the result of the preceding block on that path.

```python
from patchling import smartapply

files = {"src/app config.py": "retries = 2\ntimeout = 10\n"}
edit = (
    '`src/app config.py`\n'
    '<<<<<<< SEARCH\n'
    'timeout = 10\n'
    '=======\n'
    'timeout = 30\n'
    '>>>>>>> REPLACE\n'
)
updated = smartapply(edit, files)
assert updated == {"src/app config.py": "retries = 2\ntimeout = 30\n"}
```

SEARCH matches whole lines exactly first. A uniform indentation shift or trailing spaces and tabs can also match. Missing or ambiguous matches raise `SmartApplyError`. Empty SEARCH is for an absent or empty file. A whole-file code fence after a path replaces its contents, including the final line ending.

## Add, update and delete

An envelope can contain several operations for the same path. Here an added file changes a second time before the result is returned.

```python
from patchling import smartapply

files = {"obsolete.txt": "old\n", "about.txt": "unchanged\n"}
edit = """*** Begin Patch
*** Add File: title.txt
+tea
*** Update File: title.txt
@@
-tea
+Tea
*** Delete File: obsolete.txt
*** End Patch
"""
candidate = smartapply(edit, files)
assert candidate == {"title.txt": "Tea\n", "about.txt": "unchanged\n"}
```

`Delete File` removes its target without checking old lines. For a checked deletion, use a [unified diff containing every original line](../api.md#create-change-and-delete-files).

## Write a reviewed snapshot

Write a reviewed candidate to an empty temporary directory and read it back. `save_files` writes supplied paths and creates directories. It leaves omitted paths untouched, including files that disappeared from an in-memory result.

```python
from pathlib import Path
from tempfile import TemporaryDirectory
from patchling import apply_diff, save_files

with TemporaryDirectory() as directory:
    save_files({"src/title.txt": "tea\n"}, directory)
    diff = "--- a/src/title.txt\n+++ b/src/title.txt\n@@ -1 +1 @@\n-tea\n+Tea\n"
    changed = apply_diff(directory, diff)
    assert changed
    assert Path(directory, "src/title.txt").read_text(encoding="utf-8") == "Tea\n"
```

The Python `apply_diff` function works locally on disk. It returns `False` for a failed match or no change. To inspect a result in memory first, use [`smartapply_detailed`](../api.md#smartapply_detailed).
