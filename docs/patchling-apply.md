# Apply an existing patch

Use `patchling-apply` (legacy name `gptpatch`) with a proposal you already reviewed. It reads the patch you supply. **Running it without a mode can send file contents to a repair model and write the result immediately.**

Patchling 0.9.7 and later support two offline modes. Use **`--check`** to test a patch without changing files and **`--local-only`** to apply it without calling a model. If either flag is missing from `patchling-apply --help`, [upgrade Patchling](installation.md#install-via-pip) or use Git for local checks.

## Pick the application method

| Method | Network behavior | Write behavior |
| --- | --- | --- |
| `git apply --check diff.patch` | Local | Checks Git compatibility without writing |
| `git apply diff.patch` | Local | Applies the reviewed Git patch |
| `patchling-apply --check diff.patch` | Local | Tests Patchling’s matcher without writing |
| `patchling-apply --local-only diff.patch` | Local | Validates all edits before writing. Stops on a mismatch |
| `patchling-apply --check --smart-match diff.patch` | Local | Tries the local part of `--local-first` without writing |
| `patchling-apply --local-only --smart-match diff.patch` | Local | Tries the same matcher and writes only after all sections match |
| `patchling-apply --recovery-dir ../run diff.patch` | Local | Writes complete files and checkpoints unfinished files privately |
| `patchling-apply --resume ../run --check` | Local | Verifies the checkpoint and current project without writing |
| `patchling-apply --resume ../run --local-only` | Local | Checks every affected file before writing any remaining project changes |
| `patchling-apply --resume ../run --repair-pending` | Allows paid requests for eligible unresolved windows | Writes only complete files |
| `patchling-apply --status ../run` | Local | Reads the last saved background state |
| `patchling-apply --reconnect ../run` | OpenAI retrieval only | Saves the accepted proposal privately |
| `patchling-apply --resume ../run --export-pending PATH` | Local | Previews packet size. Add `--packet FILE` to save it |
| `patchling-apply --resume ../run --packet FILE --stage-correction PATCH` | Local | Checks and stages a reviewed one-file answer. Add `--check` to preview only |
| `patchling.apply_diff(directory, diff)` in Python | Local | Validates local matches, then writes changes |
| `patchling-apply --local-first diff.patch` | Tries the library matcher per section and requests repairs only for unresolved sections | Writes successful files independently |
| `patchling-apply --dumb diff.patch` | Tries local application first. An unmatched unified hunk can trigger model calls | Can write through either path |
| `patchling-apply diff.patch` | Uses the CLI model path for ordinary unified edits. Deletions and SEARCH/REPLACE run locally | Writes successful paths independently |

A model repair can differ from a literal translation of the patch. Review the resulting files before keeping them. If a local match fails, compare the patch with the current text before deciding whether to allow a repair.

For a proposal with many files, `--local-first` uses the same local matching as Python's `smartapply`, including context relocation, identifier adaptation and matching just the edited lines. Repeated sections for a path run in order. A mismatch in one file leaves other local matches on the local path. The older `--dumb` mode first tries the entire patch at its specified positions. If that fails, it can send all ordinary edits for repair. Use `--local-only` when sending source text to a model is unacceptable.

Within one section, `--local-first` can also keep individual hunks local
when Patchling locates them independently. A repair window can overlap
another edit. Its surrounding source must stay unchanged. A rejected
window prevents writing any of that file's edits. If locating the hunks
fails, the repair model may still receive the entire file.

All modes check disk targets first. Use project-relative paths to regular files. Patchling refuses conflicting paths such as a file and its child, targets with multiple hard links, symbolic links as file targets and paths containing `..`. For a hard-linked file, make an independent copy at the intended path before retrying. Multiple sections with the same exact path are applied in order. A successful `--check` tests the current paths and contents. Write permissions, later edits and available disk space can still affect the actual apply.

## Replay a local-first proposal

A patch saved by `patchling --apply --local-first --save-diff` can have the
right context at a different line number. The ordinary offline commands
require the declared positions. To repeat the local matching step in a
clean copy of the original source, run

```bash
patchling-apply --check --smart-match ../proposal.patch
patchling-apply --local-only --smart-match ../proposal.patch
```

The second command checks the files again. One unmatched section stops the
whole patch before any writes. Neither command calls a provider. Use
`--smart-match` only with one of these offline modes. It can relocate edits,
adapt identifiers, match only the changed lines, or preserve a slightly
different outer context line. Review the resulting diff and run your tests.
The saved proposal contains the original edits. If a model repaired a
section during the first application, the saved proposal alone may be
insufficient to reproduce the result.

When generation used `--anchored-context`, include it on both commands
above. This adds a fallback for a single stale context row near the edge
of a hunk or a shortened quote between separate replacements. Both
require unique exact lines and preserve the actual source row.
See the [matching conditions](cli.md#scope-and-options).
It also recounts well-formed hunks and can preserve a narrowly identified
comment gap or skip a complete postimage. Use it with `--smart-match`
in offline modes or `--local-first` for model-assisted application.
Recovery modes enable anchored matching automatically.

For a saved proposal, start with `--check --smart-match --anchored-context
--diagnostics`. The [recovery guide](recovery.md) explains how to interpret
the v2 JSON, stage matches, resume safely and run a trusted validator.
The [background commands](recovery.md#reconnect-to-an-accepted-generation)
and [correction packets](recovery.md#request-a-one-file-correction) require
a development build. Check `patchling-apply --help` for availability.
`--apply-json` by itself selects the v1 receipt.

## Usage

Provide a UTF-8 patch file or pass the patch text with `--diff`. The patch file path is relative to your shell’s working directory. `--project-dir` must name an existing directory. For the current directory, omit the option or use `.`. Patchling rejects a blank value. Check the patch first.

```bash
patchling-apply --check diff.patch --project-dir ./checkout
```

If you see `Patch matches locally. No files written.`, the patch matches the current files. To write the changes, run the following command. It checks the files again before writing.

```bash
patchling-apply --local-only diff.patch --project-dir ./checkout
```

Look for `Patch applied locally.` before testing the result. If either command reports `Local check failed.`, compare the named file with the patch. A previous run may already have applied the edit. Check for that change before retrying.

| Option | Behavior |
| --- | --- |
| `--model ID` | Override `PATCHLING_SMARTAPPLY_MODEL`. Default `tencent/hy4-flash` |
| `--openai` | Use `OPENAI_API_KEY` with [direct OpenAI](cli.md#direct-openai). Defaults to `gpt-6-luna` |
| `--reasoning-effort VALUE` | Set the model's effort for repairs, for example `none` on GPT-6 Luna |
| `--project-dir DIR` | Target directory, default current directory |
| `--max_tokens N` | Limit each model response. Otherwise sized from the input |
| `--verbose` | Include the diff and additional diagnostics |
| `--nobeep` | Disable completion alerts |
| `--version` | Print the installed version and exit |

See [configuration](installation.md#configuration) for repair credentials and base URL.

## Exit status and recovery

Successful application or a successful check exits `0`. A missing deletion target or an identical file creation can be a valid no-op. In that case the offline modes print `Patch matched. No changes needed.` and exit successfully. An empty or invalid patch, a refused edit, an unsafe target or a failed write produces a nonzero exit. Check for stale input, incomplete deletion hunks and explicit creates that would replace an existing file.

HTTP 401, 402 or 403 stops new repair requests in the same batch. Fix the key, account access or balance before retrying. Up to eight requests may already be running. Local operations such as deletions can still succeed.

The message that a repair reply arrived means Patchling can now validate it. The file can still fail validation or change on disk before the write. Read the final counts and exit status. After a failed apply, inspect the worktree before retrying. Successful changes to other paths can remain. A new run may encounter text that has already changed.

```bash
git status --short
git diff
```

Read untracked files separately. Fix the failing sections against the current state, then rerun relevant tests. See [troubleshooting](troubleshooting.md).
