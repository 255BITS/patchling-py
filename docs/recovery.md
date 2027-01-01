# Recover a proposal

Use a saved diff to find the first mismatch, keep safe edits and resume
without regenerating a proposal. Recovery requires Patchling 0.9.9 or newer.
Check `patchling-apply --help` for `--resume` before using an installed build.

## Inspect a saved diff

Start in the project root with the source the author saw. Review the diff
before allowing writes. This command reads the files and makes no requests.

```bash
patchling-apply --check --smart-match --anchored-context --diagnostics ../proposal.patch
```

If everything matches, replace `--check` with `--local-only` to apply the
whole proposal offline. Every file must pass preflight. To keep progress
when some edits fail, use a checkpoint instead.

## Keep progress and resume

Choose **one** starting command. Use a new directory outside the repository.
The first command works offline with a reviewed patch. The alternative
sends the selected source and goal to the configured generation provider.

```bash
patchling-apply --recovery-dir ../run --diagnostics ../proposal.patch
```

```bash
patchling "Update the labels" src/ --apply --recovery-dir ../run \
  --save-diff ../proposal.patch --diagnostics
```

Both start with local matching. A complete file is written independently.
Each incomplete file stays unchanged on disk. Its matching hunks are staged
privately, including independent hunks after a mismatch. A later section
for that same path waits for its predecessor. An unresolved edit gives
exit status `1`. To require all files to match before **any project write**,
add `--local-only` to the saved-diff command. This still saves the checkpoint.

For generation, Patchling reserves the directory and records the request
before dispatch. It never retries a lost submission. A complete reply and
its input snapshots are checkpointed before the optional `--save-diff` copy.
If saving that copy fails, review `../run/proposal.patch` and resume.
If `generation_unresolved` appears, no complete proposal was checkpointed.
Check the provider's history before explicitly starting another run. An
[OpenAI background proposal](#reconnect-to-an-accepted-proposal) can be read again.
If the source changed during generation or `preflight_interrupted` appears,
the checkpoint keeps the received proposal and usage but cannot establish
all original inputs. Review `proposal.patch` against the current source
and start a new offline check. Resume will refuse that unsafe checkpoint. Only for
a background proposal can `--reconnect` finish an interrupted check.
With `--openai` select an author such as `--model gpt-6.3-astra`.
Recovery permits Luna for merging only.

Read the failing hunk and compare the source. If the intended result is
clear, finish just the pending edit in the live file. For a uniquely
located conflict, Patchling accepts an exact old block or the full
requested result between its anchors. Keep the surrounding bytes and
already completed files intact. Check, then resume.

```bash
patchling-apply --resume ../run --check --diagnostics
patchling-apply --resume ../run --local-only --diagnostics
```

The check writes nothing. Both commands verify paths, saved hashes and the
current files, skip completed work and re-evaluate pending hunks in order.
Running the last command again after success makes zero writes and zero
requests. If `stale_resume` appears, compare the worktree with the saved
source. Preserve unrelated edits and prepare a new reviewed diff against
the current files if the original proposal no longer fits.

The directory contains an immutable `proposal.patch`, a versioned
`manifest.json` and source and staged text snapshots named by SHA-256.
Keep it private. On POSIX the directory is owner-only and files are mode
`0600`. Patchling authenticates the manifest for this project and directory
with a local key under `$XDG_STATE_HOME/patchling/recovery.key`, defaulting
to `~/.local/state/patchling/recovery.key`. Resume as the same user in the
same checkout. Moving the directory, losing the key or editing saved files
can prevent a resume. Keep the key private and retain it while any
checkpoint is in use. Remove the directory when recovery is complete.

## Reconnect to an accepted proposal

*Needs a version after 0.9.10.* A long OpenAI generation can be read again
after your terminal closes or the deadline passes. Start it in the background
with a new recovery directory. **This costs money and applies the edits** if
it finishes normally.

```bash
patchling "Update the labels" src/ --openai --model gpt-6.3-astra \
  --openai-background --apply --recovery-dir ../run --diagnostics
```

After an interruption, do not run that command again. It would pay for a
second proposal. Look at the saved state from the same project root instead.
This needs no key and no network, and also works while the first command waits.

```bash
patchling-apply --status ../run
```

| `background.status` | What to do |
| --- | --- |
| `accepted` | Run `--reconnect`. If it stops with `recovery_busy`, the first command is still waiting |
| `completed` | The proposal is in the directory. Review it and resume. If `preflight_error` is `preflight_interrupted`, run `--reconnect` again. For any other `preflight_error`, compare the proposal with the current files yourself |
| `submission_uncertain` | No usable reply arrived. OpenAI may still have accepted the request. Check provider history before you spend again |
| `failed` or `expired` | There is no usable proposal. A new one needs a new directory and costs money |

For `accepted`, set `OPENAI_API_KEY` for the same account and read the proposal.

```bash
patchling-apply --reconnect ../run
```

It waits for at most 30 minutes plus the completion window.
`--generation-timeout SECONDS` changes that. It only sends GET requests. It
never submits, repairs or validates anything and never changes project files.
After a timeout, a refused key, an unreadable reply or a network error, run it again. Once the
proposal is saved, running it again sends nothing. Review `proposal.patch`
in the directory, or `correction.patch` for a correction after a failed
validation. Then check and apply it as usual.

```bash
patchling-apply --resume ../run --check --diagnostics
patchling-apply --resume ../run --local-only --diagnostics
```

If a file that the proposal edits has changed since the start, or was not
among the files you selected, reconnect saves the proposal and stops with
`stale_write` or `unsafe_target`. Resume will refuse it too. Check
`proposal.patch` against the current files instead.

Both commands print the v2 JSON receipt. `background.can_reconnect` is true
when `--reconnect` can still finish the job. These codes can appear in `errors`.

| Code | Meaning |
| --- | --- |
| `background_pending` | The wait ended first, or you ran `--resume` before `--reconnect`. Reconnect |
| `background_unavailable` | OpenAI does not know the ID. Check that the key belongs to the same account. The ID is kept |
| `retrieval_failed` | The key was refused, or the reply did not say clearly how the job ended. The ID is kept |
| `preflight_interrupted` | The proposal is saved, but its source files could not be read or saved, for example on a full disk. Reconnect. That sends nothing |
| `missing_provider_key` | Set `OPENAI_API_KEY` |
| `background_failed`, `background_expired`, `background_submission_uncertain` | See the table above |
| `empty_proposal` | The reply had no diff |
| `no_background_job` | This directory was not started with `--openai-background`, or the run came from 0.9.10 or earlier |
| `checkpoint_write_failed` | The directory could not be written. If this happens before submission, nothing was sent |

The ID is stored only in the private `manifest.json` and is removed once the
proposal is saved or has failed. The file also holds the model, the start time,
the names of all files you selected, and SHA-256 hashes of these files and of
the request. It never holds your API key or the prompt. OpenAI keeps the response
[only for a limited time](https://developers.openai.com/api/docs/guides/background),
so reconnect soon. For your own storage in Python, use
[`reconnect_openai_diff`](api.md#reconnect_openai_diff).

## Read the receipt

`--apply-json` alone selects v1. `--diagnostics` selects v2. Standard output
contains one JSON object. Human messages go to standard error. Check the
exit status and `ok` first. Here are selected fields from an offline check
where the requested deletion differs from the current second line.

```json
{
  "version": 2,
  "ok": false,
  "apply": {"changed": [], "failed": ["labels"], "preflight_failed": true},
  "repair": {"requests": 0},
  "hunks": [{
    "path": "labels", "section": 1, "hunk": 1, "stage": "local",
    "ranges": [[1, 3], [1, 3]], "candidates": [[1, 3]],
    "status": "pending", "reason": "deletion_mismatch",
    "source_line": 2, "column": 1, "expected_length": 3, "actual_length": 6,
    "actual_sha256": "6cdfd271da635d491e37a2b4a1044b306e6e9e039aeadee95bb355efadf8cb33"
  }]
}
```

Sections are numbered per path, hunks per section. Line and character
positions start at one. Each range is `[start, count]`. `ranges` gives the
declared old and new ranges. `candidates` can include a diagnostic estimate.
`source` gives a verified span, `counts` the recounted rows and `staged`
the span after preceding confirmed changes. Hashes identify the proposal,
section, hunk and input. Mismatch hashes cover the expected and actual rows.

| Evidence | Next step |
| --- | --- |
| `matched` or `satisfied` | The hunk matched locally or its entire result was already present. Check `apply.changed` for actual writes. |
| `context_mismatch` | Inspect the indicated context row. Preserve current values when resolving the edit. |
| `deletion_mismatch` | The text to remove differs. Review the exact data before changing it. |
| `ambiguous_match`, `overlapping_hunk` or `no_anchor` | Supply more unique context or correct the hunk order. Remove a `\ No newline at end of file` line that does not fit the line number. |
| `missing_file` | Correct the path in the patch, or the project directory. To create the file, use `--- /dev/null` and only `+` rows. |
| `label_mismatch` | No match belongs to the line named by the `@@` label. Check whether the edit is already in the block below that line. If not, correct the label, or split a hunk that also changes lines outside the block. Without the label the hunk could change another block. |
| `unverified_gap` | Matching the old rows would skip unproven source text. Include the exact intervening lines as context. |
| `blocked` with `prior_section` | Finish the earlier section of this path first. |
| `repair.status` of `rejected` | Inspect the separate repair reason, such as `neighborhood_mismatch` or `intent_mismatch`. The local mismatch is still recorded. |
| `errors` with `invalid_manifest`, `digest_mismatch` or `stale_write` | Stop and check the saved state and concurrent changes. |

To see text around a mismatch, add `--diagnostic-excerpts ../private.json`
to an **apply** command. This opts into a new private file with up to 96
characters per fragment. Common credentials are redacted. Treat excerpts,
logs and checkpoints as sensitive. `--check` rejects file output.

## What can match

Strict matching stays available. The opt-in anchored path recounts
well-formed update hunks and pure new-file additions. Indexed Git patches
and whole-file deletions retain their count checks. The new fallback looks
for unique, ordered, non-overlapping spans and requires exact deletions.
It can retain one gap of up to three short standalone `// ` prose comments
with at least two matching old rows on either side, context at both ends
and an exact context row before the gap. It refuses ambiguous matches,
suspected directives, multiline literals and malformed operations.
A standalone replacement line never proves completion. The complete
postimage must be unique with nonblank context on both sides.

The [smart matcher](cli.md#scope-and-options) can also adapt identifiers
and handle certain stale context rows. For conservative in-memory replay
use [`apply_anchored`](api.md#apply_anchored). JavaScript 0.3.6 and Rust
also offer `applyAnchored` and `apply_anchored` respectively.
To inspect a partial proposal in memory, use [`plan_anchored`](api.md#plan_anchored)
in Python or Rust, or `planAnchored` in JavaScript. Each returns the
complete file map, staged text for pending paths and update hunk decisions.

## Allow a pending repair

Recovery never requests a merge by default. A paid attempt requires
`--repair-pending` on the start or resume command. It cannot be combined
with `--check` or `--local-only`. `--repair` and `--model-first` belong to
runs without a checkpoint and are refused here. For example, to use direct OpenAI for a
checkpoint started from a saved patch without provider settings, run

```bash
patchling-apply --resume ../run --repair-pending --openai \
  --model gpt-6-luna --reasoning-effort none --diagnostics
```

Patchling sends only eligible, independently located pending windows and
their edits. It requires exact deletions, checks retained rows and verifies
the assembled edit. It never widens a recovery request to the whole file.
If a reply was lost or the process stopped after recording dispatch,
review the provider history. The same request is never silently resubmitted.
`repair` counts this invocation. `recovery` adds cumulative generation and
repair counts, known tokens and requests whose outcome is unknown.

## Validate the assembled project

Supply a trusted executable and arguments as a JSON array. The program
runs only after a complete application, without a shell, in a directory
inside the project. The default is the project root. Use an absolute
executable path for tools outside the system search path.

```bash
patchling-apply --resume ../run --local-only --diagnostics \
  --validate '["python3","-m","unittest","discover"]' \
  --validation-cwd . --validation-timeout 60 --validation-output-limit 4096
```

The example shows the default limits in seconds and bytes. The maximum
retained output is 65,536 bytes from combined stdout and stderr. The
restricted environment omits provider credentials. A validator can still
read files, write or use the network. Only run trusted code. A checkpoint
records the result by command fingerprint and round. Supply the command
again on resume if the initial application was incomplete. A completed
check with identical settings is reused.

`validation` distinguishes `passed`, `launch_failed`, `timeout` and
`nonzero_exit`. A failed check leaves the application result intact and
returns nonzero. A recorded `interrupted` check requires review. Validator
text stays out of the JSON receipt.

Only the generating CLI can spend a corrective generation. The default
budget is zero. This example authorizes one extra request after a nonzero
validator exit and one more validation if the correction applies.

```bash
patchling "Update the labels" src/ --apply --recovery-dir ../labels-run \
  --openai --model gpt-6.3-astra --reasoning-effort xhigh \
  --validate '["python3","-m","unittest","discover"]' \
  --corrections 1 --diagnostics
```

The original generation provider and settings are reused, including
NanoGPT when configured. The author receives the original task, previous
diff, current affected files and bounded diagnostic. A correction can
edit only previously touched files still present. Luna is excluded as a
corrective author. No further generation follows a repeated failure,
timeout, launch error or exhausted budget. Inspect `correction` and
`validation` separately from the original `apply` result.
