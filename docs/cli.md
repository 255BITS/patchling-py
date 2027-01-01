# Patchling CLI reference

```text
patchling "goal" [files or directories ...] [options]
```

Run from the project root. Paths are positional. Options can appear before, between or after them. Use `patchling --version` to inspect your installation and `patchling --help` to list its options. The legacy command is `gptdiff`.

## Preview, propose or write

Start with `patchling "goal" src/` and choose a mode.

| Option | Result |
| --- | --- |
| None | Prepares a text preview, copied to the clipboard if available or written to `prompt.txt` |
| `--call` | Asks the configured model for a proposal and saves a new `diff.patch` in the current directory |
| `--apply` | Generates a diff, matches it locally and writes the edits directly to the project |

A plain preview skips diff generation. On macOS and Linux it tries `pbcopy`, `wl-copy` or `xclip` as appropriate. If the clipboard is unavailable, Patchling creates a new `prompt.txt`. Move an existing file first. Older releases can overwrite it.

The preview joins the system and user messages as text. It includes the selected sources and Patchling's sample diff, which shows the model the expected format. The sample is not an edit to apply. Some models receive the instructions twice. You can check this with `--model` before sending anything. The preview omits image data and provider-specific message formatting. Version 0.9.6 omits some instructions.

The preview token count estimates the size of that text. After a model call, the generation count comes from the provider and covers only that reply and its input. Filtering and file repairs can add charges. If the provider omits counts, check its usage records before retrying.

**Two options can use the network even in preview mode.** `--filter-relevant` can make model requests. `--prepend` with a URL fetches that URL. A failed fetch stops the command so that your instructions cannot silently disappear. The optional [token counter](installation.md#optional-token-counting) can download its encoding on first use.

If you omit paths and the input exceeds 10,000 estimated text tokens, Patchling asks once before filtering or generating. This includes a filtered preview. Press Enter to cancel or type `y` to proceed. Cancellation exits successfully without a model request. The estimate covers the unfiltered text prompt. It excludes individual filter requests, images, response tokens and later repairs. Version 0.9.6 can filter files before asking.

With `--call`, an existing `diff.patch` stops the command before generation. Move that file if you want another proposal. The command returns `1` on an empty response, no parsed file patch or save failure. It prints the proposal if a write fails after generation. Generating a patch does not establish that it applies. Inspect the target paths and contents.

Look for `Wrote diff.patch for review` before opening the file. A generation reply can contain only prose. If that happens, the command quotes the reply and leaves the project alone. Check that the goal asks for an edit and that the selected paths contain the code you want to change.

```bash
patchling "Rename load_config to read_config" src/config.py tests/test_config.py --call
git apply --check diff.patch
```

After review, `git apply diff.patch` applies an exact Git-compatible patch. [`patchling-apply`](patchling-apply.md) supports a local check, local application and provider-assisted repair. Avoid calling `patchling "goal" --apply` to apply a reviewed file because it **generates a fresh proposal**.

`--apply` takes precedence if both flags are present.

### Choose how edits are merged

`--apply` always calls a model to write the diff. Merging that diff into your files is a separate step, and **it calls no model unless you allow it**. The same flags work with [`patchling-apply`](patchling-apply.md).

| Flag | How edits are merged | Merge requests |
| --- | --- | --- |
| None | Local matching. One edit that does not fit stops the whole patch before anything is written | None |
| `--repair` | The same matching, but of several [equal places](patchling-apply.md#equal-places) it takes the nearest. Then a model repairs the edits that do not fit. Each finished file is written, even if another one fails | Only for edits that do not fit |
| `--model-first` | A model merges every ordinary edit, even one that fits. Deletions and SEARCH/REPLACE edits stay local | At least one for each edited file |

`--local-first` is the earlier name for `--repair` and still works. Patchling 0.9.10 and earlier behave like `--model-first` when no flag is given. They do not have `--repair`, so use `--local-first` there.

If an edit does not fit, the command exits with `1` and names the file and hunk. It keeps the proposal in `diff.patch`, or where `--save-diff` put it. If `diff.patch` exists, it uses `diff-2.patch` and so on. The same happens if a selected file changed during generation or if the proposal names a missing file.

The message says what to do next. If a model can help, it prints a `patchling-apply --repair` command. That command repairs the proposal you already paid for. Running `patchling "goal" --apply --repair` again would pay for a new one.

**A repair model alone does not turn repairs on.** `--applymodel`, `--apply-reasoning-effort` and `PATCHLING_SMARTAPPLY_MODEL` need `--repair` or `--model-first`. If you set one without them, Patchling says that it is not used. With [`--recovery-dir`](recovery.md), use `--repair-pending` in place of `--repair`.

See [exit status and recovery](patchling-apply.md#exit-status-and-recovery).

### Keep the proposal during application

```bash
patchling "Update the menu" src/ --apply --repair --save-diff ../menu.patch
```

The CLI saves the generated diff before the first edit or repair. This gives
you the original proposal even if a later file fails. Review the patch against
a clean copy of the same starting files. For a local replay, use
`patchling-apply --local-only ../menu.patch` there. This checks the line
positions in the patch. When the generator got those positions wrong, try
[offline smart matching](patchling-apply.md#replay-a-saved-proposal)
to use the same matcher as `--apply`. A proposal omits any subsequent
model repairs.

With `--call`, `--save-diff PATH` chooses the review file in place of
`diff.patch`. Choose a fresh path in an existing writable directory.
An existing file or link stops the command before paid requests. If another
process creates the path during generation, the CLI leaves that file intact
and stops before editing the project. Store proposals privately because they
can contain source text.

## Direct OpenAI

With `--openai`, requests use `OPENAI_API_KEY` and the direct OpenAI API. By default, generation, repair and chat relevance use `/v1/chat/completions`. The optional Decisions filter uses `/v1/decisions`. The CLI ignores Patchling and GPTDIFF key, model and base URL settings for that invocation. Each role defaults to `gpt-6-luna`. Explicit model flags override individual chat roles. The normal NanoGPT defaults still apply on the next invocation without the flag.

With `--recovery-dir` or `--corrections 1`, explicitly select a non-Luna
author using `--model`. Luna can still merge eligible pending windows.

This example sends the selected text to OpenAI and **writes edits immediately**. Run in a disposable copy. Filtering, generation and repair can each incur charges.

```bash
patchling "Update the error page and its test" src/ tests/ --openai --apply --repair \
  --filter-relevant --filter-model gpt-6-luna --filter-reasoning-effort none \
  --model gpt-6.3-astra --reasoning-effort xhigh \
  --applymodel gpt-6-luna --apply-reasoning-effort none
```

For review first, replace `--apply --repair` with `--call` and remove the last line. Each effort is independent. Omit the generation or repair flag to use that model's default. The literal value `none` requests disabled reasoning where supported. Check the provider's supported values for each model. GPT-6 on direct OpenAI counts reasoning toward the completion limit and omits temperature.

### Long-running proposals

Add `--openai-background` to an `--openai` call if a long generation could outlast the connection. Patchling submits one proposal to `/v1/responses` and polls its ID. It retries interrupted reads, rate limits and transient server errors during polling. It never repeats the submission. Filtering and repair use their usual endpoints.

```bash
patchling "Simplify the renderer" src/ --openai --openai-background --call \
  --model gpt-6.3-astra --reasoning-effort xhigh --generation-timeout 1800
```

Use this option only if [OpenAI's temporary background storage](https://developers.openai.com/api/docs/guides/background) is acceptable for the selected files. Patchling sends `store: false`, but polling still requires temporary retention. Stopping the CLI or reaching its deadline can leave a billable job running. Starting the command again creates a new job. Only completed assistant text can become a proposal.

With `--call` alone, the job's ID is lost when the process stops. In versions after 0.9.10, `--apply --recovery-dir ../run` saves the ID before the first poll. If the run is interrupted, read the proposal later instead of paying again.

```bash
patchling-apply --status ../run
patchling-apply --reconnect ../run
```

The first command sends nothing. The second only reads the accepted proposal and changes no project files. See [reconnect to an accepted proposal](recovery.md#reconnect-to-an-accepted-proposal).

#### Unattended proposals

When a proposal can wait, request a completion window for that one generation.

```bash
patchling "Simplify the renderer" src/ --openai --openai-background --call \
  --model gpt-6.3-astra --openai-completion-window 2h
```

| Window | Processing | Default client deadline |
| --- | --- | --- |
| `soonest` (default) | Provider default | 30 minutes |
| `2h` | Standard | 2 hours 30 minutes |
| `8h` | Standard | 8 hours 30 minutes |

OpenAI offers [discounted model tokens on eligible requests](https://developers.openai.com/api/docs/guides/background#use-discounted-completion-windows). The window is a target starting at acceptance. Each successive proposal has its own window. Check model support and shared Batch/Background limits before queuing work. A rejected window stops the command without a higher-priced fallback.

`--generation-timeout` replaces the entire client deadline in seconds, including the polling allowance. A shorter timeout can leave a paid proposal running after the CLI exits. Filtering and repair keep their usual pricing and deadlines.

## Direct Claude

With `--anthropic`, generation, corrections and repair use the Claude Messages API at `https://api.anthropic.com`. The key comes from `CLAUDE_API_KEY`, or `ANTHROPIC_API_KEY` if that is empty. The CLI ignores Patchling and GPTDIFF key, model and base URL settings for that invocation. Each role defaults to `claude-sonnet-5-6`. This flag requires 0.9.10 or newer. Check `patchling --help` for it. Install the client first:

```bash
pip install 'patchling[anthropic]'
```

This example sends the selected text to Anthropic and **writes edits immediately**. Run in a disposable copy. Generation and repair can each incur charges.

```bash
patchling "Update the error page and its test" src/ tests/ --anthropic --apply --repair \
  --reasoning-effort medium --apply-reasoning-effort low --max_tokens 128000
```

* Efforts are `low`, `medium`, `high`, `xhigh` and `max`. Omit the flag to use the model's default.
* Replies are streamed. `--generation-timeout` limits the whole generation, and is checked as the reply arrives.
* Thinking counts toward `--max_tokens`, and the log shows its share. If a reply reaches the limit before its patch is complete, lower the effort. Generation defaults to 64,000 tokens. Repairs add 16,000 to the usual size.
* Busy and failed connections are retried only before a reply starts. A reply that is cut off, refused or lost is never applied or requested again.
* `--openai`, `--filter-relevant`, `--temperature` and `--anthropic_budget_tokens` cannot be combined with it.

When Claude rejects a request, `generation_error` in the receipt names the error type, such as `rate_limit_error` or `credit_balance`, and `generation_http_status` has the status. The provider's own message is not shown because it could quote your files.

## Scope and options

With no paths, Patchling scans the current directory. A directory scan skips symlinks, Git metadata and undecodable text. Built-in patterns exclude dotfiles, `prompt.txt`, `diff.patch`, `diff-2.patch` to `diff-99.patch` and some document and patch formats. The scanner reads Git-style patterns from `.gitignore` and then `.gptignore` in the working directory. A later `!` rule can re-include an ignored file if its parent is scanned.

Files passed explicitly bypass scan exclusions. If you name a link directly, Patchling can read the file or scan the directory it points to. The scanner skips links encountered inside the directory. A missing path or an explicitly named file that cannot be read as UTF-8 stops the command. Overlapping paths contribute each file once. Inspect the preview, especially for credentials and private text.

An existing path like `src/../src` uses the same scan rules as `src`. If a directory link would make `..` lead to a different directory from the shortened name, the command stops before requesting a patch. Check the direct path shown in the message and use it if it selects the files you intended.

Check shell variables before using them as paths. A blank argument such as `patchling "edit" "" --call` stops before scanning or sending files. Version 0.9.6 silently skips an empty file argument and can still send the goal. Use `.` to select the current directory explicitly. As with other explicit paths, this skips the large-scan confirmation.

A model can propose edits to **other paths**. `--apply` allows new files but stops before repair and writes if a proposal targets an existing file outside the original input selection. Include that file explicitly or use `--call` and review the patch. Version 0.9.6 can send those files for repair and change them. A separately invoked `patchling-apply` reads just the supplied patch and current project. It has no record of your earlier selection.

Use `--call` to review edits to files with multiple hard links. Before applying, make an independent copy at the target path. Patchling stops because writing through one name could change the other paths too.

| Option | Behavior |
| --- | --- |
| `--model ID` | Generation model, overriding `PATCHLING_MODEL` |
| `--openai` | Use the direct OpenAI credential, endpoint and defaults for all model requests |
| `--anthropic` | Use the direct Claude credential, endpoint and defaults for all model requests. See [direct Claude](#direct-claude) |
| `--reasoning-effort VALUE` | Effort for generation only |
| `--openai-background` | With `--openai`, submit one diff through the Responses API and poll for completion |
| `--openai-completion-window {soonest,2h,8h}` | With `--openai-background`, select a completion target for diff generation. Defaults to `soonest` |
| `--generation-timeout SECONDS` | Positive provider timeout per generation attempt. Background mode shares the deadline across submission and polling. See [unattended proposals](#unattended-proposals) for the defaults |
| `--repair` | With `--apply`, let a model repair the edits that do not fit. Also called `--local-first`. See [how edits are merged](#choose-how-edits-are-merged) |
| `--model-first` | With `--apply`, send every ordinary edit to a model, even one that fits |
| `--anchored-context` | With `--apply`, also try unique exact anchors around stale context, an omitted comment or a complete postimage. Off by default. Cannot be combined with `--model-first` |
| `--apply-json` | With `--apply`, write one JSON result to standard output and send diagnostics to standard error |
| `--diagnostics` | Request the [v2 receipt](recovery.md#read-the-receipt) with hashes, hunk decisions and refusal reasons |
| `--diagnostic-excerpts FILE` | Save bounded mismatch fragments in a new private file. Implies `--diagnostics` |
| `--recovery-dir DIR` | Start a [private checkpoint](recovery.md) while applying. Stage pending files and try local matches without automatic repair requests |
| `--repair-pending` | Allow paid repair of eligible pending windows in recovery mode. Takes the place of `--repair` there |
| `--validate JSON_ARGV` | Run the caller's [bounded validator](recovery.md#validate-the-assembled-project) after a complete apply |
| `--corrections 0\|1` | Budget at most one corrective generation after a nonzero validator exit. Defaults to zero |
| `--applymodel ID` | Model for `--repair`, `--model-first` and `--repair-pending`, overriding `PATCHLING_SMARTAPPLY_MODEL`. Independent of `--model` |
| `--apply-reasoning-effort VALUE` | Effort for that model |
| `--temperature NUMBER` | Generation temperature, default `1.0` |
| `--max_tokens N` | Cap for generation and apply requests. By default generation uses 30,000 and repair sizes the output budget from the input |
| `--prepend VALUE` | Prefix system instructions with literal text, contents of a local file, or text fetched from an HTTP(S) URL |
| `--image PATH` | Add a base64-encoded image to generation. Repeat for multiple images |
| `--anthropic_budget_tokens N` | Thinking budget for direct Anthropic generation |
| `--nowarn` | Skip the large-request confirmation for filtering and generation |
| `--verbose` | Include diagnostics such as paths, prompts and raw model output. Logs may contain sensitive text |
| `--nobeep` | Disable completion alerts |

After the usual library matchers, the CLI can handle a typo in one
outer context line of a hunk. It needs three lines of context on each side,
a unique exact interior including every deletion, and a close match to the
outer line. A single identifier can also differ (for example, `index` vs
`item.index`) on a long outer line if its other text matches exactly.
For two or more replacements grouped into one hunk, the outer line can
also differ when **each** replacement deletes a line of at least 12
non-padding characters that occurs exactly once in the source. This still
requires the exact interior, the opposite edge and all the other context.
The source text wins for that line. This also applies to
`patchling-apply`, except to `--check` and `--local-only` without
`--smart-match`.

If a section needs repair and Patchling can locate all its hunks separately,
`--repair` tries each hunk against its original source window. Only
unmatched hunks need repair requests. A window can include surrounding
text from other hunks. The model must preserve that text. Patchling checks
the combined edits before writing the file. If the hunks cannot be located
unambiguously, a repair request can still include the whole file.

With `--anchored-context` a final local fallback can preserve one stale
context row among the first or last two lines of a hunk, even when the
text differs substantially. It requires a single contiguous insertion
or replacement, normally with at least three context rows on each side. All other
rows, including both neighbors and every deletion, must match literally.
At least three distinct matching lines of 16 or more characters after
trimming must be unique in the file. Each side needs one of these anchors.
A replacement also needs one in the removed text. This fallback skips
explicit end-of-file markers and never changes the stale line.

For a replacement at the beginning or end of a file, one side can have
just two context rows if both match exactly and reach the actual file
boundary. The other side still needs at least three rows. Only its
outermost row may differ, and its first 16 characters after indentation
must still match. The same unique anchors are required.

For several replacements in one hunk, `--anchored-context` can also
recognize a single omitted substring in an unchanged line **between**
replacements. Each replacement must remove exactly one unique line of at
least 16 characters after trimming and add at least one nonblank line.
The hunk must have at least three exact context lines on each outer edge,
including a unique line of that length at each end. The shortened quote
needs two consecutive exact context rows on either side. It must still
match at least 16 characters after indentation at the start and eight
before trailing whitespace at the end. The source row must fit in 1,024
characters. Every other row must match exactly. The original line survives
intact, including the omitted text.

The [anchored matcher](recovery.md#what-can-match) also recounts valid
hunks and can preserve an omitted standalone comment or skip a complete
postimage. The existing identifier and context strategies remain available.
A unique location alone cannot
establish whether an edit still makes sense. Review the diff and run tests,
especially if the surrounding control flow has changed. For offline replay,
pass the [same flag to `patchling-apply`](patchling-apply.md#replay-a-saved-proposal).

### Inspect partial writes from a script

```bash
patchling "Change the labels" src/ --apply --repair --apply-json \
  --save-diff ../labels.patch > ../labels-result.json 2> ../labels.log
```

Use a fresh destination for each output. After argument parsing,
`--apply-json` reserves standard output for one object. Check the process
exit status and `ok` before publishing. A failed command can leave successful
edits on disk. Keep the log and the saved patch private because they can
contain source text.

* `version` is 1. Each completed stage reports its model, `prompt_tokens`,
  `completion_tokens` and `total_tokens`. A null stage means no result was
  available. Consumers of earlier v1 reports can treat absent fields as null.
* `filter` counts files `examined`, `selected`, `cached` and `failed_open`.
  Token counts exclude cached decisions. Local skips and shared decisions
  mean the number of files can differ from the number of requests.
* `generation` covers the proposal request, including the selected source.
  When a reply hits the output limit or the provider refuses it, this field
  retains any reported token counts. In that case `ok` is false, `apply` is
  null and the CLI discards the partial proposal. Include these counts when
  adding up the cost of retries.
* With `--openai` or `--anthropic`, `generation.prompt_tokens_details` can include
  `cached_tokens` (reads) and `cache_write_tokens` (writes). Both count
  toward `prompt_tokens`. With 600 input tokens, 250 reads and 50 writes,
  300 input tokens remain at the ordinary rate. Missing counts are unknown.
  A reported zero is preserved. Impossible counts are omitted. Use the
  provider's billing records for the rates and any discounts.
* A transport timeout during diff generation adds `"generation_error": "timeout"`.
  The CLI exits with failure, leaves `generation`, `repair` and `apply` null,
  and preserves any earlier filter counts. The provider may have processed
  the request. Budget for that possibility before retrying. A model reply
  containing the words “request timed out” cannot set it.
* If the initial OpenAI background POST returns HTTP 5xx without a
  response resource, `generation_error` is `"background_submission"`.
  `generation_http_status` is the HTTP status. `generation_retry_after`
  gives integer seconds from Retry-After, zero when absent, or null if the
  value cannot be read as seconds. Patchling never repeats the POST. A
  missing job ID leaves billing uncertain. Allow for the cost of both
  requests if you decide to retry. Errors while polling never set this field.
* If polling reaches the deadline after OpenAI accepted the request,
  `generation_error` is `"background_pending"`. Usage and the proposal
  are unknown. Patchling makes no edits. The field is absent on success.
  With `--recovery-dir`, [reconnect](recovery.md#reconnect-to-an-accepted-proposal)
  before you spend again.
* `repair` counts model `requests`, `replies` and replies `with_usage`. Each
  repair window can incur a separate request. A rejected rewrite or truncated
  reply can still add tokens. When all edits applied locally, `requests` is
  zero and `model` is null.
* `apply` is null if no application result was returned. Otherwise it
  contains sorted arrays of `changed`, `unchanged` and `failed` paths.
  `preflight_failed` means that nothing was written because the patch or a
  target is invalid or, without `--repair`, because an edit does not fit.
* `rejected_repairs` is the subset of failed paths where the model rewrite
  failed validation. Provider errors, file conflicts and unsafe paths stay
  out of that subset. Compare files with the original snapshot before any
  retry. Treat missing or malformed output as an incomplete operation.

For example, `jq '{filter, generation, repair}' result.json` shows the three
stages separately. Compare the token savings from sending fewer files to the
generation model with the cost of filtering and repair at each model's rates.
Counts can be partial when a provider omits usage, declines a request or fails
during a call. Check provider records for billing.

## Relevance filter

`--filter-relevant` asks a model to select files for generation. It can send every eligible path and its content or preview to that model. The filter can increase total cost. A malformed answer or exhausted request keeps the file. Check the decisions to see why a file was kept.

The filter summary counts reused decisions separately. A fully cached pass needs no new filter requests. A partial token count includes only the checks with reported usage. Even when every filter decision comes from the cache, `--call` and `--apply` still request a new proposal.

**Filtering narrows the generation prompt only.** A generated patch can still name a skipped or dropped file. If it was in your original selection, `--apply` can change it, and with `--repair` or `--model-first` it can send its contents to the repair model. To limit what you share, select explicit input paths and use `--call` to review the proposal before applying it.

```bash
patchling "Add logging to the request handlers" src/ --filter-relevant \
  --filter-concurrency 4 --filter-decisions decisions.json --call
```

| Option | Behavior |
| --- | --- |
| `--filter-task TEXT` | Give the relevance model a separate task. The default is the positional goal. |
| `--filter-model ID` | Overrides `PATCHLING_FILTER_MODEL` |
| `--filter-api chat\|decisions` | Defaults to chat. Decisions requires `--openai` and uses GPT-6 Luna. |
| `--filter-threshold P` | Decisions keeps scores at or above P. Default 0.10, range 0 through 1. |
| `--filter-keep PATH` | Keep an exact input path even when the filter votes no. Repeat for more paths. |
| `--filter-no-score-kept` | Skip relevance requests for all `--filter-keep` paths. Generation still receives the complete files. |
| `--filter-skip-over-budget` | Skip scoring each optional file that cannot fit alongside the pins. Requires `--filter-budget-bytes`. |
| `--filter-budget-bytes N` | Limit the complete source section sent to generation to N UTF-8 bytes, including each file's header. |
| `--filter-reasoning-effort VALUE` | Override the filter's default reasoning effort |
| `--filter-concurrency N` | Maximum simultaneous checks, default 8 |
| `--filter-cache PATH` | Persist decisions to a JSON cache |
| `--filter-max-bytes N` / `--filter-max-tokens N` | Per-file input thresholds of 200,000 bytes and 12,000 estimated tokens. `0` disables that limit |
| `--filter-oversize MODE` / `--filter-binary MODE` | `include`, `exclude` or `truncate`. Defaults are `truncate` for oversize and `exclude` for binary |
| `--filter-skip-pattern GLOB` | Add a case-insensitive exclusion. Repeat for additional globs |
| `--filter-no-skip-generated` | Disable default exclusions for generated files and lockfiles |
| `--filter-decisions PATH` | Write per-file decisions as JSON |

Include `--filter-relevant` whenever you pass a filter option. The command stops before generation if the flag is missing. Version 0.9.6 can ignore the options and send the unfiltered input, including files matching a skip pattern.

### Keep a contract in a growing project

```bash
patchling "Change the routing cost" src/ --openai --filter-relevant \
  --filter-api decisions --filter-keep src/contracts.py \
  --filter-budget-bytes 120000 --filter-decisions ../selection.json --call
```

When a goal combines a feature request and recurring delivery instructions,
describe the source changes in `--filter-task`. Both chat and Decisions use
the supplied text for relevance. The full positional goal still appears
in the preview and goes to generation.

```bash
patchling "Change bridge fares, update the demo and include a migration note" src/ \
  --filter-relevant --filter-task "Bridge costs, pathfinding and demo routes" \
  --filter-keep src/contracts.py --filter-cache ../relevance-cache.json
```

Use literal text for this option. The classifier receives the same task for
every candidate. If only the delivery instructions change, unchanged files
can reuse cached scores. Change the filter task whenever the source work changes.

Paths use the working directory. Pinned files receive a relevance check by
default, which lets you audit the classifier. Add `--filter-no-score-kept`
when you already know these files are necessary and want to avoid paying for
their scores. The report marks these local inclusions with `skipped_reason`
set to `kept`. The filter leaves any cached score in place for future runs.
Python callers can pass `keep_paths=["src/contracts.py"]` to `filter_relevant`
or `afilter_relevant` for the same local inclusion.

If your pinned files already fill most of the budget, add
`--filter-skip-over-budget`. For a budget of 120,000 bytes with 100,000 pinned
bytes, the filter can skip every optional file larger than 20,000 bytes up
front. An exact fit still receives a check. The calculation includes the
full UTF-8 source and its file header, even if the classifier would see a
short preview. The limit is applied independently to each candidate here.
Scores still decide how to spend the remaining budget among files that fit.

Skipped inputs have `skipped_reason` set to `budget` and no model score.
The filter neither reads nor writes their cached votes. These paths cannot
produce uncertain model replies. Explicit inclusion and exclusion policies
still take precedence. If no files remain and any checks were skipped for
size under this option, the CLI stops before generation. Without the option
you can still audit scores for large inputs. Python callers with their own
prompt layout can supply a collection of exact paths as `budget_exclusions`
to `filter_relevant` or `afilter_relevant`.

An unknown pin, a pin excluded by a skip or size policy, or a budget too small
for required files stops generation. The filter reserves space for pins,
explicit policy inclusions and uncertain answers. It considers the remaining
positive answers in descending probability, breaking ties in input order.
Chat answers use input order. A file that does not fit is skipped whole so a
smaller file may fit later. The prompt keeps the original order. If every
positive answer would be dropped, generation stops.

The report shows the final decision and its reason alongside the original
score or reply. Different limits can reuse the same cached scores. The
limit applies only to source text. Allow for instructions, images, the
filter requests, output and any model repairs when planning costs.

Use separate paths for the cache, its lock directory (for example, `cache.json.lock/`) and the decision report. Keep them outside the project. With the same options, later filtered scans skip these paths, including files used to coordinate cache writes.

A run can refresh a previous decision report. If another program creates or changes the report while the filter runs, the CLI stops before generation. Check that file and choose a fresh `--filter-decisions` path before retrying. The filter may already have made requests. A failed cache write warns and lets the run continue, so the next run may repeat checks.

If the filter keeps zero files, the CLI says so and generation can still use the goal without source files. This is useful when adding a new file.

An HTTP 401, 402 or 403 stops new checks. Requests already sent can still be billed. Check the key, model access or balance before retrying. If the account is rejected or every answer is uncertain, `--call` and `--apply` stop before generation and return `1`. Review the decision report or try a different task. Version 0.9.6 can proceed to generation in these situations.

Chat prompt version 4 uses 1,024 output tokens per check. The default effort is `none` for the exact IDs `tencent/hy4-flash`, `xiaomi/mimo-v2.6-flash` and `xiaomi/mimo-v2.6-pro`, and `low` for other IDs. For request details and cache behavior, see [filter_relevant](api.md#filter_relevant).

### Scored relevance with OpenAI Decisions

```bash
patchling --openai --filter-relevant --filter-api decisions \
  --filter-threshold 0.1 --filter-cache ../relevance-cache.json \
  --filter-decisions ../decisions.json "Fix the invoice total" src/ tests/
```

This preview sends eligible source files to the [OpenAI Decisions API](https://developers.openai.com/api/docs/guides/decisions) using `OPENAI_API_KEY`. It can incur charges. Each valid predicate has a `probability` in the JSON report. Lower thresholds keep more context. Inspect the dropped paths before choosing a higher threshold. Repeating the same check with a different threshold reuses cached probabilities. Refusals, malformed answers and exhausted requests keep the file without caching the failure. Omit `--filter-reasoning-effort` for Decisions. Generation and repair keep their own model and effort settings.

## Environment variables

`PATCHLING_LLM_API_KEY` and `PATCHLING_LLM_BASE_URL` configure generation and filtering. The CLI apply step can use separate credentials and a separate endpoint with `PATCHLING_SMARTAPPLY_API_KEY` and `PATCHLING_SMARTAPPLY_BASE_URL`. See [configuration and model precedence](installation.md#configuration).

Generation, CLI repair and filtering each default to `tencent/hy4-flash` in Patchling 0.9.10. To use the same alternative model for generation and CLI repair, set both model variables or pass both options.

```bash
patchling "Update the timeout" settings.py --model qwen/qwen4-35b-a3b \
  --applymodel qwen/qwen4-35b-a3b --apply
```
