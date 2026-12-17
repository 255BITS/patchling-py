# Recover a proposal

Use a saved diff to find the first mismatch, keep safe edits and resume
without regenerating a proposal. Recovery requires Patchling 0.9.9 or newer.
Check `patchling-apply --help` for `--resume` before using an installed build.
The new background and one-file commands below require a development
build with `--reconnect` and `--export-pending` in its help.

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
For a [background job](#reconnect-to-an-accepted-generation), check status
first. Otherwise check the provider's history before starting another run.
If the source changed during generation or `preflight_interrupted` appears,
the checkpoint keeps the received proposal and usage but cannot establish
all original inputs. Review `proposal.patch` against the current source
and start a new offline check. Resume will refuse that unsafe checkpoint.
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

## Reconnect to an accepted generation

To make a long OpenAI request recoverable, start it with a fresh private
directory. **This command spends money and can apply edits** if it finishes.

```bash
patchling "Update the labels" src/ --openai --model gpt-6.3-astra \
  --openai-background --apply --recovery-dir ../run --diagnostics
```

If the terminal closes or the deadline passes, work from the same project
root. Do not repeat the generation command. Read the last committed status,
even while the original process is polling. This requires no key or network.

```bash
patchling-apply --status ../run
```

| `background.status` | What to do |
| --- | --- |
| `submission_uncertain` | No usable ID was recorded. The POST may have reached the provider. Check provider history before spending again. |
| `accepted` | If the original process has stopped, reconnect promptly. `recovery_busy` means another process still holds the checkpoint. |
| `completed` | Inspect the saved proposal and any `preflight_error`. Check application and validation separately. |
| `unavailable`, `expired` or `failed` | The response could not be retrieved or produced no usable proposal. Check the provider before deliberately starting a new request in a new directory. |

Only `accepted` has `can_reconnect: true`. With `OPENAI_API_KEY` for the
original account, retrieve the same response. An optional
`--generation-timeout SECONDS` limits this wait.

```bash
patchling-apply --reconnect ../run
```

Reconnect uses GET only. It never submits, filters, repairs, runs a
validator or writes project files. A timeout or transient failure can
leave the job eligible for another reconnect. Once saved, repeating
reconnect makes no request and adds no usage. Review `proposal.patch`
(or `correction.patch` for a validator correction) in the checkpoint.
If a selected input changed, the proposal and usage remain available,
but `stale_write` blocks application. Otherwise check and apply explicitly.

```bash
patchling-apply --resume ../run --check --diagnostics
patchling-apply --resume ../run --local-only --diagnostics
```

Supply `--validate` again on the last command to run a trusted validator.
Status and reconnect return v2 JSON. `ok` describes that command alone.
Public job fields include phase, model, start time and request SHA-256.
Only the private checkpoint holds the accepted ID and input hashes.
Patchling records the ID before polling and drops it at a terminal outcome.
The provider's [temporary retention](https://developers.openai.com/api/docs/guides/background/)
still applies with `store: false`. Checkpoints created without an ID,
including those from 0.9.9, cannot recover one later.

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
| `ambiguous_match`, `overlapping_hunk` or `no_anchor` | Supply more unique context or correct the hunk order. |
| `unverified_gap` | Matching the old rows would skip unproven source text. Include the exact intervening lines as context. |
| `blocked` with `prior_section` | Finish the earlier section of this path first. |
| `repair.status` of `rejected` | Inspect the separate repair reason, such as `neighborhood_mismatch` or `intent_mismatch`. The local mismatch is still recorded. |
| `errors` with `invalid_manifest`, `digest_mismatch` or `stale_write` | Stop and check the saved state and concurrent changes. |

### Locate a skipped line

When all old rows appear in order but would skip an executable line, the
hunk still fails with `unverified_gap`. A unique alignment identifies the
first skipped line and every skipped range. For example, if the source
contains an extra `return` on line 7, a receipt can include

```json
{
  "status": "pending",
  "reason": "unverified_gap",
  "source_line": 7,
  "column": 1,
  "gaps": [{"source": [7, 1], "patch_row": 5}]
}
```

`patch_row` counts hunk body rows from one, including additions and
deletions. It points at the first old-side row **after** the gap.
The header and no-newline markers do not count. On a refused hunk,
`candidates` and `staged` may only estimate the position. Use `gaps` for
the skipped ranges. If repeated rows allow several alignments, the
receipt sets `gap_ambiguous: true` and omits a precise line and excerpt.
No alignment that skips unverified text authorizes a write or a repair.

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

## Request a one-file correction

An omitted statement may require a decision about behavior. If the
unfinished file alone is enough, select just that file for a fresh
proposal. When the author also needs the prior matches and the failed
edit, export a packet. Start with a size preview from a pending update.

```bash
patchling-apply --resume ../run --export-pending src/menu.py
patchling-apply --resume ../run --export-pending src/menu.py --packet ../input.json
```

The first command writes nothing. The second creates a new private file.
Both return `packet.bytes` and `packet.estimated_tokens`. The estimate
rounds up one token per four characters and excludes the author brief,
message formatting and output. Repeat `--dependency PATH` on both commands
to include specific read-only files. Keep the packet private. It contains
the full `staged_text`, staged and pending hunks, bounded context when
available, source and stage hashes, and one `expected_output_paths` entry.
Completed files are omitted unless explicitly selected as dependencies.
`pending_dependency` means the same resume could change a requested input.
Choose a stable dependency or complete its changes before exporting.
Only existing files with pending unified updates are eligible.
For an older 0.9.9 checkpoint, export can update a skipped-line
explanation from the same verified input without rewriting the old receipt.

Review the contents before sharing them with a human or a separate,
explicitly chosen author. Ask for a unified diff against **`staged_text`**.
Keep the original packet unchanged. Review the answer for intent and
save it as `../answer.patch`. These steps need no provider.

```bash
patchling-apply --resume ../run --packet ../input.json --stage-correction ../answer.patch --check
patchling-apply --resume ../run --packet ../input.json --stage-correction ../answer.patch
patchling-apply --resume ../run --local-only --diagnostics
```

The first command checks the answer without saving. The second accepts it
as the reviewed resolution for the whole file and stages it privately.
Patchling checks packet integrity, project and dependency hashes, target
scope and local applicability. It rejects other paths, creations, deletions
and unresolved hunks. These checks cannot judge the author's design.
Only the final command installs remaining changes. It rechecks dependencies
and skips completed files. The original proposal and earlier decisions
stay in the checkpoint. Keep any separate author usage in your own records.

## Allow a pending repair

Recovery never requests a merge by default. A paid attempt requires
`--repair-pending` on the start or resume command. It cannot be combined
with `--check` or `--local-only`. For example, to use direct OpenAI for a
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
