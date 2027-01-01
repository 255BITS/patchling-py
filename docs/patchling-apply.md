# Apply an existing patch

Use `patchling-apply` (legacy name `gptpatch`) with a proposal you already reviewed. It matches the patch against your files and writes the result. **It calls no model and needs no key unless you add `--repair`, `--model-first`, `--dumb` or `--repair-pending`.** If one edit does not fit, it writes nothing, exits with `1` and names the file and hunk.

**Check your version first.** In Patchling 0.9.10 and earlier, running it without a mode sends file contents to a model and writes the result immediately. If `patchling-apply --help` does not list `--repair`, use `--check` and `--local-only`, which never call a model. Patchling 0.9.7 and later have both.

## Pick the application method

| Method | Network behavior | Write behavior |
| --- | --- | --- |
| `git apply --check diff.patch` | Local | Checks Git compatibility without writing |
| `git apply diff.patch` | Local | Applies the reviewed Git patch |
| `patchling-apply diff.patch` | Local | Finds edits that moved or whose context changed a little. Writes only after all sections match |
| `patchling-apply --check --smart-match diff.patch` | Local | Tests the same matcher without writing |
| `patchling-apply --check diff.patch` | Local | Tests the line positions in the patch without writing |
| `patchling-apply --local-only diff.patch` | Local | Applies at the line positions in the patch. Writes only after all sections match |
| `patchling-apply --local-only --smart-match diff.patch` | Local | Like running without a mode, but [equal places](#equal-places) do not stop it. Also works in 0.9.9 |
| `patchling-apply --recovery-dir ../run diff.patch` | Local | Writes complete files and checkpoints unfinished files privately |
| `patchling-apply --resume ../run --check` | Local | Verifies the checkpoint and current project without writing |
| `patchling-apply --resume ../run --local-only` | Local | Checks every affected file before writing any remaining project changes |
| `patchling-apply --resume ../run --repair-pending` | Allows paid requests for eligible unresolved windows | Writes only complete files |
| `patchling-apply --status ../run` | Local | Prints the saved state of an [OpenAI background proposal](recovery.md#reconnect-to-an-accepted-proposal) |
| `patchling-apply --reconnect ../run` | Reads a proposal that OpenAI already accepted. Never submits one | Saves it in the checkpoint only |
| `patchling.apply_diff(directory, diff)` in Python | Local | Validates local matches, then writes changes |
| `patchling-apply --repair diff.patch` | Matches locally and requests repairs only for unresolved sections | Writes successful files independently |
| `patchling-apply --dumb diff.patch` | Tries the line positions in the patch. An unmatched unified hunk can trigger model calls for every edit | Can write through either path |
| `patchling-apply --model-first diff.patch` | Sends every ordinary unified edit to a model, even one that fits. Deletions and SEARCH/REPLACE run locally | Writes successful paths independently |

A model repair can differ from a literal translation of the patch. Review the resulting files before keeping them. If a local match fails, compare the patch with the current text before deciding whether to allow a repair.

`--local-first` is the earlier name for `--repair`. Both names do the same.

For a proposal with many files, the default and `--repair` use the same local matching as Python's `smartapply`, including context relocation, identifier adaptation and matching just the edited lines. Repeated sections for a path run in order. With `--repair`, a mismatch in one file leaves other local matches on the local path. The older `--dumb` mode first tries the entire patch at its specified positions. If that fails, it can send all ordinary edits for repair.

Within one section, `--repair` can also keep individual hunks local
when Patchling locates them independently. A repair window can overlap
another edit. Its surrounding source must stay unchanged. A rejected
window prevents writing any of that file's edits. If locating the hunks
fails, the repair model may still receive the entire file.

All modes check disk targets first. Use project-relative paths to regular files. Patchling refuses conflicting paths such as a file and its child, targets with multiple hard links, symbolic links as file targets and paths containing `..`. For a hard-linked file, make an independent copy at the intended path before retrying. Multiple sections with the same exact path are applied in order. A successful `--check` tests the current paths and contents. Write permissions, later edits and available disk space can still affect the actual apply.

## Replay a saved proposal

A patch saved by `patchling --apply --save-diff` can have the right context
at a different line number. On their own, `--check` and `--local-only`
require the declared positions. To repeat the local matching step in a
clean copy of the original source, run

```bash
patchling-apply --check --smart-match ../proposal.patch
patchling-apply --local-only --smart-match ../proposal.patch
```

The second command checks the files again. One unmatched section stops the
whole patch before any writes. Neither command calls a provider. Use
`--smart-match` only with one of these offline modes. Without a mode it is
already on. This matcher can relocate edits, adapt identifiers, match only
the changed lines, or preserve a slightly different outer context line.
Review the resulting diff and run your tests.
The saved proposal contains the original edits. If a model repaired a
section during the first application, the saved proposal alone may be
insufficient to reproduce the result.

When generation used `--anchored-context`, include it on both commands
above. This adds a fallback for a single stale context row near the edge
of a hunk or a shortened quote between separate replacements. Both
require unique exact lines and preserve the actual source row.
See the [matching conditions](cli.md#scope-and-options).
It also recounts well-formed hunks and can preserve a narrowly identified
comment gap or skip a complete postimage. It also works without a mode and
with `--repair`. With `--check` and `--local-only` it needs `--smart-match`.
Recovery modes enable anchored matching automatically.

For a saved proposal, start with `--check --smart-match --anchored-context
--diagnostics`. The [recovery guide](recovery.md) explains how to interpret
the v2 JSON, stage matches, resume safely and run a trusted validator.
`--apply-json` by itself selects the v1 receipt.

## Usage

Provide a UTF-8 patch file or pass the patch text with `--diff`. The patch file path is relative to your shell’s working directory. `--project-dir` must name an existing directory. For the current directory, omit the option or use `.`. Patchling rejects a blank value. Check the patch first.

```bash
patchling-apply --check --smart-match diff.patch --project-dir ./checkout
```

If you see `Patch matches locally. No files written.`, the patch matches the current files. To write the changes, run the following command. It checks the files again before writing.

```bash
patchling-apply diff.patch --project-dir ./checkout
```

Look for `Patch applied locally.` before testing the result. If a line says `Some context differed, so review this edit.`, compare that file with the patch. To accept only the line positions in the patch, use `--check` and then `--local-only`.

If the patch does not fit, no file changes. The message names the first hunk that does not fit in each file:

```text
Patch refused. No files written.
src/labels.py hunk 2: a line to remove differs at line 41 (deletion_mismatch).
To let a model repair it, run the command again with --repair. A repair can send file text to a provider and cost money.
```

Compare the named line with the patch before you decide. The [recovery guide](recovery.md#read-the-receipt) says what to do for common reasons such as the one in brackets. If the message suggests `--anchored-context`, the patch fits without a model. If it says `The patch is already applied.`, there is nothing to do. The exit status is still `1`. With `--anchored-context` an applied patch succeeds without changes, unless it repeats an insertion as described next.

**An edit that is already there is refused.** If the lines that a hunk adds are in place between or beside its context, no mode adds them again or asks a model. Look at the file. If the edit is there, leave it out. If the file needs the lines twice, show the first copy as unchanged lines. Patchling 0.9.10 and earlier add the lines again unless you pass `--anchored-context`. A hunk without any unchanged lines is added again in every version, unless you pass `--anchored-context`.

### Equal places

If the old lines of a hunk occur more than once in the file, its line number has to be one of those places. Otherwise Patchling cannot tell which one is meant and refuses the patch. Text after the second `@@` does not count if the hunk has a line number.

```text
Patch refused. No files written.
compose.yml hunk 1: its old lines are not at line 9 but at lines 3, 7, 11. The nearest is line 7 (ambiguous_match).
Correct the line number after @@ in the patch, then run the command again.
To change the nearest place instead, run the command again with --local-only --smart-match.
```

`--repair` and `--smart-match` take the nearest place. They print a line that starts with `Review` and names it. So `--check --smart-match` can pass with such a line where running without a mode refuses the patch. `--anchored-context` never uses the line number, so there the hunk needs more unchanged lines.

A hunk without any unchanged or removed lines goes where its line number says, even if the file has moved. Patchling prints a `Review` line for it too. `--anchored-context` refuses it.

### Incomplete patches

A proposal that stops in the middle of an edit is refused as a whole. Patchling notices a diff fence that is never closed, and a last hunk that is shorter than its header says and has no change left, or that ends in a `+` or `-` line and does not lack the same number of old and new lines. A complete patch whose header counts one added line too many looks the same and is refused too. So is a whole-file block for an existing file that holds a line such as `...` or `# rest of the script stays the same`. Ask for the proposal again, with a higher output limit if the model reached it. [What is not noticed](https://github.com/255BITS/patchling/blob/main/docs/executor-contract.md#incomplete-replies) is in the contract.

### Options

| Option | Behavior |
| --- | --- |
| `--repair` | Let a model repair the edits that do not fit. Also called `--local-first` |
| `--model-first` | Send every ordinary edit to a model, even one that fits |
| `--anchored-context` | Also match stale context by exact anchors, and recognize an applied patch. Cannot be combined with `--model-first` or `--dumb` |
| `--model ID` | Model for repairs. Overrides `PATCHLING_SMARTAPPLY_MODEL`. Default `tencent/hy4-flash` |
| `--openai` | For repairs, use `OPENAI_API_KEY` with [direct OpenAI](cli.md#direct-openai). Defaults to `gpt-6-luna` |
| `--anthropic` | For repairs, use [direct Claude](cli.md#direct-claude) |
| `--reasoning-effort VALUE` | Set the model's effort for repairs, for example `none` on GPT-6 Luna |
| `--project-dir DIR` | Target directory, default current directory |
| `--max_tokens N` | Limit each model response. Otherwise sized from the input |
| `--verbose` | Include the diff and additional diagnostics |
| `--nobeep` | Disable completion alerts |
| `--version` | Print the installed version and exit |

A repair setting alone does not turn repairs on. If you set `--model`, `--openai`, `--anthropic`, `--reasoning-effort`, `--max_tokens` or `PATCHLING_SMARTAPPLY_MODEL` and run without a mode, Patchling says that it is not used and matches locally.

`--repair` cannot be combined with `--check`, `--local-only`, `--model-first` or `--dumb`. With `--recovery-dir` and `--resume`, use [`--repair-pending`](recovery.md#allow-a-pending-repair) in place of `--repair`.

See [configuration](installation.md#configuration) for repair credentials and base URL.

## Exit status and recovery

Successful application or a successful check exits `0`. A missing deletion target or an identical file creation can be a valid no-op. In that case the command prints `Patch matched. No changes needed.` and exits successfully. An empty or invalid patch, a refused edit, an unsafe target or a failed write produces a nonzero exit. Check for stale input, incomplete deletion hunks and explicit creates that would replace an existing file.

Without a model, a refused patch leaves every file alone. The rest of this section is about `--repair`, `--model-first` and `--dumb`.

HTTP 401, 402 or 403 stops new repair requests in the same batch. Fix the key, account access or balance before retrying. Up to eight requests may already be running. Local operations such as deletions can still succeed.

The message that a repair reply arrived means Patchling can now validate it. The file can still fail validation or change on disk before the write. Read the final counts and exit status. After a failed apply, inspect the worktree before retrying. Successful changes to other paths can remain. A new run may encounter text that has already changed.

```bash
git status --short
git diff
```

Read untracked files separately. Fix the failing sections against the current state, then rerun relevant tests. See [troubleshooting](troubleshooting.md).
