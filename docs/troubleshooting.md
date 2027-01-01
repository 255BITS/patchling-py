# Troubleshooting

## No patch appeared

A command without `--call` or `--apply` previews the prompt. Check the terminal for the clipboard or `prompt.txt` destination. `--call` creates a new `diff.patch`. An older release can behave differently. Run `patchling --version` and check [installation](installation.md).

If `diff.patch` exists, move it before generating another patch. The CLI checks for an existing file before contacting the model. A save failure after generation prints the proposed diff and returns a failure status. Use a directory where you can create and link files.

If a preview says it cannot replace `prompt.txt`, move the old preview and try again. Treat previews as private because they can contain your selected source files.

The library extracts fenced `diff` blocks. A provider may return only prose or an empty block. Confirm `parse_diff_per_file(diff)` has the expected targets. Never apply a partial response after `IncompleteCompletionError`.

## A model call failed

- Check that a key is available without printing the key itself. Run `python -c "from patchling import resolve_api_key; print(bool(resolve_api_key()))"`.
- Confirm the model ID belongs to the configured endpoint. CLI repair, filtering and generation have [independent settings](installation.md#configuration).
- Use a smaller input or adjust the output limit on truncation. For HTTP 429, reduce concurrency or retry later. Inspect usage before repeating requests.
- Check `result.failed_open` after relevance filtering. A provider failure can increase the size of the next request because the file is retained.

## A file is missing from the prompt

Check the preview and the current directory. Directory scans use built-in exclusions plus patterns from `.gitignore` and `.gptignore`. A named file bypasses those scan rules. If filtering is enabled, inspect `--filter-decisions` for generated-file exclusions and oversized or binary inputs. Convert text to UTF-8 before patching.

## Git rejected the proposal

Read the hunk against the latest source. A stale line number differs from a stale deletion or a new file that already exists. For clean local checks, try `git apply --check diff.patch`. Use [`smartapply_detailed`](api.md#smartapply_detailed) to inspect per-path results in memory. Repair can contact the provider.

A rejected deletion should be checked against the **entire** current file. For conflicting creates, compare existing and proposed contents before deciding whether to make a normal update. If the file changed during model processing, prepare a new patch against the latest snapshot.

## An apply failed partway through

This can happen with `--repair`, `--model-first` or Patchling 0.9.10 and earlier. Otherwise a refused patch changes no file. Stop retries. Inspect `git status --short`, `git diff` and any new files. Successful paths may already have changed. Rebuild the failing patch against the current state and run focused checks. [Exit status and recovery](patchling-apply.md#exit-status-and-recovery) covers both CLI commands.

## The edit applied but the task still fails

Check the actual candidate against a concrete acceptance criterion. Verify path names, deletions and unrelated files as well as the intended changes. For repeated attempts, set a round limit and pass focused diagnostics to the next round. See [bounded automation](examples/automation.md).
