# Apply an existing patch

Use `patchling-apply` (legacy name `gptpatch`) to apply a proposal you already reviewed. This command can change files immediately. It does not ask the generation model for a new diff.

## Pick the application method

| Method | Network behavior | Write behavior |
| --- | --- | --- |
| `git apply --check diff.patch` | Local | Checks Git compatibility without writing |
| `git apply diff.patch` | Local | Applies the reviewed Git patch |
| `patchling.apply_diff(directory, diff)` in Python | Local | Validates local matches, then writes changes |
| `patchling-apply --dumb diff.patch` | Tries the local Python matcher first. May contact the repair model if it returns false, including on no change | Can write to disk through either path |
| `patchling-apply diff.patch` | Uses the CLI model path for ordinary unified edits. Deletions and SEARCH/REPLACE run locally | Writes successful paths independently |

`--dumb` can still use the network. For strictly local application use `git apply` or [`apply_diff`](api.md#working-on-disk). Review any repaired result because it can differ from a literal translation of the patch.

## Usage

Provide a UTF-8 patch file or pass the patch text with `--diff`. The patch file path is interpreted relative to your shell’s working directory. `--project-dir` sets the root where edits are made.

```bash
patchling-apply diff.patch --project-dir ./checkout --dumb
```

| Option | Behavior |
| --- | --- |
| `--model ID` | Override `PATCHLING_SMARTAPPLY_MODEL`. Default `xiaomi/mimo-v2.6-flash` |
| `--project-dir DIR` | Target directory, default current directory |
| `--max_tokens N` | Limit each model response. Otherwise sized from the input |
| `--verbose` | Include the diff and additional diagnostics |
| `--nobeep` | Disable completion alerts |
| `--version` | Print the installed version and exit |

See [configuration](installation.md#configuration) for repair credentials and base URL.

## Exit status and recovery

Successful application exits `0`. Deleting a missing path succeeds as a no-op. An empty or invalid patch, a refused edit, an unsafe target or a failed write produces a nonzero exit. The apply summary reports per-file failures. Check for stale input, incomplete deletion hunks and explicit creates that would replace an existing file.

After a failed apply, inspect the worktree before retrying. Successful changes to other paths can remain. A new run may encounter text that has already changed.

```bash
git status --short
git diff
```

Read untracked files separately. Fix the failing sections against the current state, then rerun relevant tests. See [troubleshooting](troubleshooting.md).
