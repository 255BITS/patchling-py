# Quickstart

Change a timeout and its documentation together. Start with an exact patch, then try a model-generated proposal using the same files.

## 1. Install

Use Python 3.10 or newer. For the interactive examples, [install the package](installation.md) and skip to step 2. To run the example script too, start in a checkout of [patchling-py](https://github.com/255BITS/patchling-py) and install the local source.

```bash
python -m pip install -e .
python examples/usage_example.py
```

The script uses a recorded completion and prints `Verified both edits in memory. No files written.` It requires no API key.

## 2. Apply and check an edit

Paste this into a Python interpreter. The diff includes a complete before-and-after line for each file, so the library can resolve both edits locally.

```python
from patchling import smartapply_detailed

files = {"settings.py": "TIMEOUT = 10\n", "README.md": "Timeout: 10 seconds\n"}
diff = """--- a/settings.py
+++ b/settings.py
@@ -1 +1 @@
-TIMEOUT = 10
+TIMEOUT = 30
--- a/README.md
+++ b/README.md
@@ -1 +1 @@
-Timeout: 10 seconds
+Timeout: 30 seconds
"""
result = smartapply_detailed(diff, files)
assert [item.status for item in result.results] == ["clean", "clean"]
assert result.files == {"settings.py": "TIMEOUT = 30\n", "README.md": "Timeout: 30 seconds\n"}
assert files["settings.py"] == "TIMEOUT = 10\n"
```

For all-or-error behavior, `smartapply(diff, files)` returns a new dictionary or raises. The detailed API keeps successful paths and reports per-file failures. Parsing and configuration errors can still raise before file processing.

## 3. Ask a model for the patch

This step uses a provider and can incur charges. Configure [a key and model](installation.md#configuration). Continue in the interpreter with the original `files` dictionary to inspect the proposal. From a source checkout, `python examples/usage_example.py --live` runs the entire example in one go.

```python
from patchling import build_environment, generate_diff, parse_diff_per_file

goal = "Increase the timeout to 30 seconds in settings.py and README.md."
proposal = generate_diff(build_environment(files), goal, timeout=60)
print(proposal)
paths = {path for path, _ in parse_diff_per_file(proposal)}
if paths != files.keys():
    raise ValueError("Expected changes to settings.py and README.md only")
```

Read the actual edits. If they look right, run `candidate = smartapply_detailed(proposal, files)`. Inspect `candidate.results` for failures and compare `candidate.files` with the expected result from step 2. A difficult hunk may trigger a separate repair request. A successful apply only establishes that the patch applied.

## 4. Work on disk

For an existing project containing these files, start in its root. Each command below is separate.

```bash
patchling "Increase the timeout to 30 seconds" settings.py README.md
patchling "Increase the timeout to 30 seconds" settings.py README.md --call
git apply --check diff.patch
```

The first command copies a preview to the clipboard or writes `prompt.txt`. The second generates a new `diff.patch` without editing source files. The Git command checks whether the patch applies. Review the file before using `git apply diff.patch`.

If Git rejects a reviewed patch, inspect the mismatched lines. Patchling also provides [`patchling-apply --check diff.patch`](patchling-apply.md) to test Patchling’s local matcher without writing. If that passes and you approve the edit, `patchling-apply --local-only diff.patch` runs the same matcher and writes the result without contacting a model. Use `patchling-apply --help` to check your installed options.

Check `git status --short` for new or deleted files and `git diff` for changes to tracked files. Run your own tests before accepting the result. Running `patchling "goal" --apply` at this point would generate a fresh proposal.
