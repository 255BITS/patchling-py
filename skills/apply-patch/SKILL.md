---
name: apply-patch
description: Apply a unified diff or SEARCH/REPLACE edit offline with patchling-apply. Use when git apply rejects a patch, when a diff has wrong line numbers or counts, or when a model-written diff must be applied without calling a model.
---

# Apply a patch offline

You need `patchling-apply` 0.9.9 or newer. Check with `patchling-apply --version`. If it is missing, ask before running `python -m pip install 'patchling>=0.9.9'`.

Save the patch outside the project. The commands below use `../change.patch`. Run them from the project root. They never call a model.

## 1. Check

```sh
patchling-apply --check --smart-match --anchored-context --diagnostics ../change.patch
```

This writes nothing. It prints one JSON object on standard output and a message on standard error. It exits with 0 if the whole patch matches.

Read these fields:

- `ok` is `true` when every edit matches.
- `hunks[].status` is `matched`, `satisfied` (the edit is already there), `pending` (not matched) or `blocked` (stopped by an earlier edit in the same file).
- `hunks[].method` is `adapted` when the matcher tolerated different context or renamed an identifier. Compare that hunk with the file before you apply it.

If `hunks` is not empty and every entry is `satisfied`, the patch is already applied. Stop.

`satisfied` is only found when the hunk has unchanged lines that are not blank above and below the edit. A hunk that only adds lines and has context on one side is `pending` with `ambiguous_match` if the lines are already there. **Version 0.9.9 reports it as `matched` instead and adds the lines a second time.** With that version, search the file for the lines first.

Do not use `apply.changed` to judge a check. It is always empty with `--check`, and matching files appear under `apply.unchanged`.

## 2. If `ok` is true, apply

```sh
patchling-apply --local-only --smart-match --anchored-context --diagnostics ../change.patch
```

This checks every file again before writing any. Now `apply.changed` lists the files written. Review them with `git diff` and `git status --short`, then run the project's tests.

## 3. If `ok` is false, fix the patch

No file was written. For each `pending` or `blocked` hunk, read `path`, `reason` and, when present, `source_line`. That is the line in the current file where the match failed.

| `reason` | What to do |
| --- | --- |
| `deletion_mismatch`, `context_mismatch` | Copy the current lines into the `-` and context rows. First check that the edit still makes sense. |
| `ambiguous_match` | If the hunk only adds lines, check whether they are already in the file. If so, the edit is applied, so leave it out. Otherwise add context lines, on both sides if you can, until only one place fits. |
| `no_anchor` | Search the file for the `+` lines. If they are there and the `-` lines are gone, the edit is already applied, so stop. Otherwise check that the file exists and that this is the right path. Then rebuild the hunk from the current file. |
| `unverified_gap` | The file has extra lines between the old rows. Add those lines as context. |
| `label_mismatch` | No match belongs to the line named after `@@`. First check whether the edit is already in the block below that line. If so, stop. Otherwise correct the label, or split a hunk that also changes lines outside the block. Do not just remove the label, since the hunk could then change another block. |
| `overlapping_hunk` | Put the hunks in file order, without overlap. |
| `newline_mismatch` | Correct the `\ No newline at end of file` marker. |
| `search_mismatch` | Copy the SEARCH text exactly from the current file. |
| `file_operation_conflict` | The patch creates a file that exists, or deletes one whose text differs. Decide which is right. |
| `prior_section` | Fix the earlier section for the same file first. |

If `hunks` is empty, the patch itself was refused. The message on standard error says why.

Go back to step 1 after each fix. If you cannot tell what the edit should be, stop and ask.

## With the MCP server

If the `patchling` MCP server is connected, call `apply_patch` with `local_only` set to `true`:

```json
{
  "diff": "--- a/note.txt\n+++ b/note.txt\n@@ -1 +1 @@\n-old\n+new\n",
  "paths": ["note.txt"],
  "local_only": true
}
```

It writes to the listed files at once. To preview, send `"files": {"note.txt": "<current text>"}` in place of `paths`. That returns the updated text and writes nothing.

`methods` names the match for each file. For `adapted`, some context differed, so compare the edit with the file. An older server has no `methods`. **The server does not notice a repeated insertion with context on one side only.** Search the file for the added lines first. Review `git diff` after each call. On a mismatch nothing changes, and `error` has `code`, `path`, `reason` and `source_line`. If the tool has no `local_only` input, use the commands above.

## Paid paths need permission

These can send source code to a paid model. Do not use them unless the user agrees:

- `patchling-apply` with `--repair`, `--local-first`, `--model-first`, `--dumb` or `--repair-pending`
- `patchling-apply` 0.9.10 or older without `--check` or `--local-only`
- `patchling` with `--call`, `--apply` or `--filter-relevant`
- The MCP tools `generate_and_apply` and `filter_relevant`, and `apply_patch` without `local_only`

A failed offline check is not permission to use a model, even if its message suggests `--repair`.
