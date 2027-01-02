# Changelog

## 0.10.2 — 2027-01-02

- **`smartapply` no longer throws away a correct repair if the diff deletes a line that the file never had.** Models sometimes invent a line inside a block that they replace. The check on repairs wanted that line to disappear, so it refused every reply. It now accepts a repair that is exactly the result of the diff without that line. The line has to stand between two deleted lines that are neighbors in the file, nothing in the file may resemble it, and the rest of its hunk has to fit in exactly one place. Two invented lines are still refused, and so is the edit without a model.

## 0.10.1 — 2027-01-02

- Fixed an `IndexError` when a model reply included a code block without a diff header, such as a command to run after a patch. This affected the January 1 GitHub prerelease from #120. Version 0.10.0 was unaffected.
- `smartapply`, `apply_partial` and both commands accept blank context lines past the end of the file in every hunk, as `apply_anchored` and `apply_diff` do. They used to refuse a hunk with two insertions as `no_match`, or ask the model. `apply_partial` reports the method `context`.

## 0.10.0 — 2027-01-01

**Update if you apply model replies. A diff could overwrite the file that it was meant to change.** Versions 0.9.9 and 0.9.10 did this, without an error, if the reply had the file name in backticks on the line directly above the diff. Other changes stop more edits that were lost, or that landed in the wrong place, and were reported as applied.

**Check before you update:** `patchling --apply` and `patchling-apply` no longer call a model unless you add `--repair`, a key from the environment no longer reaches a `call_llm` of your own, and some replies that used to pass are now refused.

- The README and the package description now lead with offline patch application and a comparison with alternatives. `smartapply` with an empty `api_key` is documented as a supported local mode.
- **Changed default:** `patchling --apply` and `patchling-apply` merge with local matching and no longer call a model. If one edit does not fit, nothing is written and the message names the file and hunk. Add `--repair` to let a model repair such edits. `--local-first` does the same. Add `--model-first` for the previous default.
- This merge refuses a hunk whose old lines occur more than once if its line number is none of those places. `--repair` and `--smart-match` still take the nearest place and now say so.
- **Added `apply_partial(diff, files)`, which applies each hunk that fits and reports on every one.** It works offline. A report has the status, the method, the line, the distance from the declared line, other possible places, rewritten names and a stable reason. Every edit in the reply has a report, also outside the code fences. One that names another file is never applied to the only file of the map. The refused hunks come back as a patch, ready for a model or a person. `accept` selects the methods, for example `["whitespace"]`. JavaScript has the same function as `applyPartial`. [When to use it](docs/api.md#apply_partial)
- `smartapply`, `smartapply_detailed` and `asmartapply` accept `local_only=True`, which never asks a model. An edit that no local step can place is refused as `no_match` or `ambiguous`.
- **A key from the environment is no longer passed to a client of your own.** `call_llm` in `generate_diff`, `agenerate_diff`, `call_llm_for_diff`, `filter_relevant` and `afilter_relevant` gets `api_key=None` unless you pass one. The exported `call_llm` now looks up `PATCHLING_LLM_API_KEY` itself, so a wrapper around it keeps working.
- **`apply_diff`, `smartapply` and both commands refuse edits that they used to report as applied:**
  - An insertion that is already there, for example with context on one side only, or on both sides where the file still fits the hunk. It used to be added again. `smartapply` reports `ambiguous` and makes no request, also for a replacement whose result is already there. An insertion without any unchanged line is still added again.
  - A proposal that stops in the middle of an edit: a diff fence that is never closed, or a last hunk that has no change left, or that ends in a `+` or `-` line and does not lack the same number of old and new lines. `apply_anchored` refuses it too, as `invalid_patch`. Most miscounted patches still apply. One is refused if its last hunk ends in a `+` or `-` line and its header counts one added line too many.
  - A whole-file block for an existing file with a line in place of code, such as `# ... rest of the file unchanged ...`, `# existing imports` or a bare `...`. It used to replace the file. `apply_anchored` refuses it too.
- **A diff below a path in backticks no longer replaces the file with the text of the diff.** This happened when the path stood alone on the line above a `` ```diff `` fence, and it was reported as a success. The diff is now applied. If comments or an `Index:` line stand above it in a fence for another language, it is refused. If the line and the file headers name different files, the reply is refused as `invalid_patch`. Only a `.diff`, `.patch` or `.rej` file can get a diff as its text. [The rules](https://github.com/255BITS/patchling/blob/main/docs/executor-contract.md#a-path-above-a-diff)
- A hunk without file headers edits the file that the line above it names, in every function. `smartapply` and `apply_diff` used to return the files unchanged without an error. They also applied a hunk below the name of a second file to the first file. Without a usable name, or below a sentence about another file, the hunk is refused as `invalid_patch`. In `apply_partial` a hunk without a name still belongs to the only file of the map.
- `smartapply` and `apply_diff` refuse a reply that has edits beside the patch: a hunk above the first file header, changed rows without `@@` outside the fences, or added or removed rows below the name of a file. They used to ignore them and report success. The output of a test in a code fence above the patch is no longer taken for an edit.
- A `+++ b/other` line below a complete hunk starts an edit of that file. It used to be inserted as a line of code.
- `smartapply` and `apply_partial` refuse more edits that fit the wrong place:
  - The diff quotes [another function](https://github.com/255BITS/patchling/blob/main/docs/alternatives.md#context-from-another-function) that is in the file, above the place. Some of these edits still go through, for example if the diff also quotes the class around both functions.
  - The line next to an insertion has changed, so that the order of the two is unclear.
- `smartapply` and `apply_diff` refuse numbered hunks that are out of order. They could edit a later copy of the same lines.
- **Line endings in a patch no longer matter if every line of the file ends the same way.** Hunks can mix LF and CRLF, and added lines get the ending of the file. `apply_anchored` and `apply_diff` used to refuse such patches, and `smartapply` could add LF lines to a CRLF file. One case remains: an insertion without any unchanged line, in a Git patch with an `index` line, keeps the line ending of the patch. Files with mixed endings keep the [stricter rule](https://github.com/255BITS/patchling/blob/main/docs/executor-contract.md).
- `apply_anchored` and `apply_diff` accept blank context lines past the end of the file, which models copy from the prompt. A plan reports the method `trailing_blank`.
- A line inserted at the top of a file goes below its byte order mark.
- `smartapply` no longer takes the nearest of several equal places if the line number names none of them. It asks the model, which can cost money, or refuses with `anchored_context=True`.
- `smartapply` and `patchling-apply` follow a renamed name only if the old lines at that place show it. They look at each use on its own, so a key, a keyword argument or a property can keep the old name. One stale context line no longer renames correct new lines, and an insertion below a renamed line no longer lands above it. More edits of renamed code apply without a model. If the lines do not settle a name, `smartapply` asks the model and `patchling-apply` refuses the patch.
- A model reply that follows a renamed name is accepted. One with the old name is refused where the file settles the new one.
- `smartapply` asks the model if the line number names another place that resembles the old lines. It used to edit the copy that fits.
- `smartapply` no longer edits a place that the label after `@@` rules out if the header has no closing `@@`, as in `@@ class Hero:`. It asks the model instead. JavaScript did so already.
- `smartapply` reports `missing_file` for an edit of a file that is not in the map. It used to ask the model.
- With `anchored_context=True`, an end-of-file marker on an added line no longer selects the last of several copies.
- The MCP server no longer uses `git apply`, which could join an added line to the last line of a file without a final line break. `methods` reports `line_number` for an insertion that only its line number placed. A repeated insertion is refused without a model request. The server needs Patchling 0.10.0.
- `patchling --apply` saves a refused proposal as `diff.patch`, or under the next free name such as `diff-2.patch`, so that it can be repaired without paying for another generation. Both commands say when a chosen repair model is not used because repairs are off.
- An interrupted OpenAI background proposal can be read again instead of paid for twice. `patchling --openai-background --apply --recovery-dir DIR` saves its ID before the first poll. `patchling-apply --status DIR` shows the saved state offline, and `patchling-apply --reconnect DIR` [reads the proposal](docs/recovery.md#reconnect-to-an-accepted-proposal) with GET requests only.
- In Python, pass `openai_background={"on_accepted": save}` to `generate_diff` and read the saved ID with [`reconnect_openai_diff`](docs/api.md#reconnect_openai_diff), as in the JavaScript and Rust packages. Failures raise the new `BackgroundError` with a stable `code`.
- `--generation-timeout` now limits the whole wait for an OpenAI background proposal. A reply that arrived slowly could extend it before.

## 0.9.10 — 2027-01-01

**Patches can no longer write into a `.git` directory.** Version 0.9.9 allowed it. `apply_diff`, `smartapply`, `save_files` and both commands now refuse such a path, also through a directory link. Files such as `.gitignore` and `.github/workflows/ci.yml` still work.

- Local refusals carry a stable `code` and `path`. `apply_anchored` and `plan_anchored` raise the exported `PatchError`. `SmartApplyError` and detailed file results report the same code. The JavaScript and Rust packages share these codes and a common test fixture.
- Unnumbered hunks no longer pick the first of several copies. A `*** End of File` line or a `@@` label can select one. A label must single out one copy in the indented block below it. Only the changed lines have to be in that block, not the context around them. If no indented block follows, as in an INI file, it must single out one copy anywhere below it. Otherwise the edit is refused. Applying the same labelled patch twice therefore no longer edits the next class.
- **`apply_diff` and `smartapply` refuse a hunk whose `\ No newline at end of file` line contradicts its line number or label.** If the old rows occur more than once, the line number or label must select the copy at the end of the file. Version 0.9.9 ignored the marker and edited the copy nearest to the line number. For such a hunk `smartapply` now asks the model, which can cost money, or fails without a key. With `anchored_context=True` or `--anchored-context` it is refused if the line number names another copy. If the line number names no copy, the edit now goes to the last copy, as in `apply_anchored`. Version 0.9.9 took the nearest one.
- A `\ No newline at end of file` line below the last old row no longer removes the final newline of a file that has one, unless the patch adds that row back unchanged.
- Every applier refuses a new file whose hunk has text but no `+` rows. `smartapply` used to create an empty file.
- Mail signatures, `diff -ru` separators and commit text around a patch are no longer read as edits. A patch that touches a file with a Markdown diff fence is applied in full. GNU epoch timestamps mark created and deleted files.
- Symbolic link and submodule patches are refused. So are unsafe new paths in `smartapply`.
- `smartapply(..., anchored_context=True)` refuses a reply without a readable edit instead of returning the files unchanged. All appliers refuse an edit left outside the diff fences, a raw patch mixed with SEARCH/REPLACE blocks and a hunk cut off before its changes.
- Invented index hashes, `new file mode` above ordinary `--- a/x` headers and notes above the first hunk no longer stop an otherwise valid patch.
- Paths such as `app/[id]/page.tsx` work above code fences and SEARCH blocks without backticks. If the line above an unused fence looks like a path that cannot be read, such as `app/my page.tsx`, a reply with other edits is refused. That file used to be skipped without an error. A whole file next to a patch is refused too.
- Anchored matching refuses an insertion with context on one side, or with blank lines at its ends, if the lines are already there. It used to add them again. The same goes for a replacement that keeps its old lines. With `--anchored-context`, `patchling-apply` names this cause.
- Anchored matching accepts a Git diff that adds text to an existing empty file.
- A code fence without a path below a whole-file or SEARCH/REPLACE block is refused by every function. A Markdown file used to be cut off at the end of its first inner fence.
- A deletion without hunks below a `diff --git` line removes only an empty file.
- When several files are refused, `smartapply` always reports the first one in the patch.
- Anchored matching refuses a `diff --git` section that holds neither a hunk nor Git metadata, only other text.
- `patchling-apply --check` says when a patch is already applied. The MCP server's `apply_patch` and `generate_and_apply` report in `methods` how each file matched, so that an adapted match is visible.
- `apply_diff` and `save_files` check that every target is writable first and restore completed files if a later write fails. An error names any file that could not be restored. `patchling-apply` no longer truncates a file when a write fails.
- The MCP server's `apply_patch` accepts `local_only` and explains a mismatch before asking for a key. It no longer lets Git drop an unnumbered hunk or move an insertion past the end of a file.
- `import patchling` and the offline functions no longer load the provider clients. Import takes about a tenth of the CPU time. The clients load on the first model request.
- Local matching stays fast with stale context, many hunks, SEARCH/REPLACE blocks and repetitive files. A context line over 1024 characters, not counting spaces, must now match the file exactly apart from whitespace and trailing semicolons. It can no longer teach a rename or place an insertion through similarity.
- Added a [guide for coding agents](docs/agents.md), an [`apply-patch` skill](skills/apply-patch/SKILL.md), `AGENTS.md` and `llms.txt`. `release.sh` no longer pushes or uploads anything.
- Added `--anthropic` to `patchling` and `patchling-apply`. Generation, corrections and repairs stream from the [Claude Messages API](docs/cli.md#direct-claude) with `CLAUDE_API_KEY` or `ANTHROPIC_API_KEY`. Install `patchling[anthropic]` to use it.

## 0.9.9 — 2026-12-16

- Added `apply_anchored`, `plan_anchored` and opt-in anchored smart application. Inspect pending hunks in memory, recognize unique complete postimages and retain omitted standalone comments.
- Added [private recovery and v2 diagnostics](docs/recovery.md) to both CLIs. Resume a saved proposal offline or explicitly allow repairs of eligible pending windows. The default `--apply-json` format remains v1.
- Run a caller-selected validator after a complete application. Generation can opt into one corrective request after a nonzero exit.

- `--openai --apply-json` preserves the reported prompt cache read and write counts on complete and incomplete generation replies. These counts are included in the input total.

- Added `--openai-completion-window` for unattended OpenAI background proposals. Select `2h` or `8h` to use Standard processing with a longer polling deadline. The default remains `soonest`.

- Both CLIs now honor `--local-first` within multi-hunk repair windows. A mismatch in one hunk no longer forces model requests for locally applicable hunks in the same section when each can be located independently.

- `--anchored-context` can preserve an unchanged line quoted with one missing substring between independently anchored replacements.

- `--apply-json` reports a server error on the initial OpenAI background submission separately from a polling failure. The CLI still submits only once.

- `--anchored-context` can match a replacement when two exact context lines reach the start or end of the file. Only the outermost context line on the opposite side may differ.

- Added `--openai-background` for long CLI diffs. Patchling submits one proposal and retries interrupted status checks. OpenAI temporarily stores the response for polling.

- `--apply-json` identifies a transport timeout during diff generation without copying raw exception text into the result. No proposal is applied and usage for that request remains unknown.
- `--apply-json` retains reported generation usage for truncated or refused replies. The CLI still discards incomplete proposals and exits with failure.

- Added opt-in `--anchored-context` for `--local-first` and offline `--smart-match`. Unique exact lines on both sides of a change can resolve a stale line near the edge of a hunk.

- Added `--filter-task TEXT` to focus relevance checks on a feature while keeping the complete generation goal.

- Added `--filter-skip-over-budget` to avoid relevance requests for files that cannot fit alongside the required source files.

- `patchling-apply --check` and `--local-only` now accept `--smart-match` to replay the local step of `--local-first` without provider access. Declared line positions remain the default.

- Added `--filter-no-score-kept` and Python `keep_paths` to skip relevance requests for required source files. File exclusions and generation limits still apply.

- Use `--save-diff PATH` to retain the original proposal before `--apply` or to select a review file for `--call`. The CLI only creates new files.

- Added opt-in GPT-6 Luna predicates for relevance checks with `--openai --filter-relevant --filter-api decisions` or `filter_relevant(..., api="decisions")`. Cached scores support offline threshold changes.

- Added `--local-first` to both CLI commands. Each section tries the library matcher and only unresolved edits can trigger a repair request. An additional narrow match preserves the source when a hunk has a single similar but misquoted outer context line and a unique, exact interior.

- Opt into direct OpenAI with `patchling --openai`, `patchling-apply --openai` or `openai_options()`. NanoGPT remains the default.
- Set reasoning effort independently for generation, repair and relevance checks. Sync and async APIs accept `reasoning_effort`.
- Set `--generation-timeout` for longer diff requests without changing repair or filtering.

## 0.9.8 — 2026-12-13

- Switched the generation, repair and filter defaults to `tencent/hy4-flash`. Explicit model choices still take precedence. The CLI, Python API and MCP server use the same defaults. Set `PATCHLING_SMARTAPPLY_MODEL` to select a separate CLI repair model.
- Relevance checks request `none` for Hy4 Flash and both MiMo 2.6 models. Cached decisions stay separate by model and reasoning effort.
- Direct OpenAI GPT-6 requests omit temperature and use `max_completion_tokens` for output limits.

## 0.9.7 — 2026-12-12

- Directory scans such as `src/../src` keep the expected files. If shortening an input path across a directory link would name a different directory, the CLI and scanner request a direct path.
- The CLI preview now includes the same text instructions as generation. The CLI distinguishes model replies from saved proposals and completed writes. It separates preview estimates, reported generation usage and cached filter decisions. A failed apply lists how many files changed, stayed the same or failed.
- A disk cache opened with a relative path stays in the original working directory. Saving after switching projects no longer redirects the write.
- Agent tools distinguish a missing model proposal from an invalid supplied patch. OpenAI and Claude tool replies explain how to recover without quoting provider errors.
- The built-in clients require a nonblank key for provider requests and never inherit an unrelated `OPENAI_API_KEY`. An explicit empty key disables the configured key for one call. Truncated, canceled and non-text answers cannot become a proposal.
- Disk writers reject hard links and conflicting targets before writing. Generated edits to existing files must stay within the original CLI selection. Filtering narrows generation only. Unchanged files and local operations are reported separately from writes and model requests.
- The CLI refuses blank input paths, filter options without `--filter-relevant` and conflicting cache and report paths before sending files. It preserves reports changed during a request. CLI and benchmark scans skip the configured cache lock directory. `load_project_files` accepts `exclude_paths` for specific files or directories.
- `smartapply` stops new repairs after the first failure. Detailed and disk applies stop new requests after HTTP 401, 402 or 403 while still processing local changes.
- Confirmation for large scans now precedes paid filtering, including in a filtered preview. The example test agent runs pytest locally and requires `--live` for model assistance.
- Local matching preserves an explicit identifier replacement when nearby context suggests the reverse rename. A missing old-file marker can be recovered from paired paths and a hunk.
- Sync and async relevance checks stop new calls on HTTP 401, 402 or 403 and report `rejected_status`. The CLI stops before generation on rejection or entirely uncertain answers. A clear empty selection can still generate a new file from the goal alone.
- Model repairs must account for additions and deletions in unaligned hunks. Response cleanup keeps single-token opening lines and embedded Markdown examples.
- MCP filters reject an empty goal. The server checks for a blank key before a request and explains incomplete replies and account rejections. It retains model indentation and final newlines with Patchling 0.9.6 or later.
- `patchling-apply --check` validates a local match without writing. `--local-only` applies it without a model. `--dumb` stops on a valid no-op and reports when it falls back to a model.
- The CLI keeps existing prompt previews, stops on missing inputs and unreadable instructions, and rejects invalid patch files or project roots with an actionable message.
- Directory scans use Git-style patterns through `pathspec`, skip nested hidden files and symlinks, and respect the caller’s ignore root. Overlapping CLI paths are deduplicated.

## 0.9.6 — 2026-12-12

### Changed

- Generation and repair now default to `xiaomi/mimo-v2.6-flash`. Existing explicit model settings still take precedence. The CLI uses `PATCHLING_SMARTAPPLY_MODEL` for a separate repair model.
- Relevance checks request `none` for MiMo 2.6 Flash and Pro and `low` for other models. Pass `reasoning_effort` to override it or `None` to omit it. Cache keys reflect the actual request.
- `patchling --call` now saves a proposed patch for review and refuses to overwrite an existing `diff.patch`. The CLI reports missing proposals and stale snapshots as failures.
- Full-file repairs preserve indentation, blank lines and the final newline in the returned code.
- Patch application checks creation collisions and incomplete deletions, preserves quoted Git filenames and handles Add, Update and Delete directives in order. Model prompts use a valid Git example. Diff extraction keeps Markdown fences in context and literal carriage returns.

- Model-backed `smartapply` checks that surviving lines keep their text and
  order, including on fuzzy deletions. Changing a line outside a parseable
  diff raises `SmartApplyError`, matching JavaScript.

- `generate_diff(prepend=...)` now takes instruction text, including literal
  HTTP(S) URLs. Existing local file paths work for one release and emit a
  `DeprecationWarning`. Read the file and pass its contents to migrate.
  The CLI's `--prepend` option continues to accept files and HTTP(S) URLs.

- Diff generation and model-backed apply use the same prompt contract in Python
  and JavaScript. Diff, apply and relevance requests repeat system instructions
  for the listed Gemini families. The relevance cache uses prompt version 4 so
  decisions made with the old model-name matching rule are recomputed.
- **Environment variables are now named `PATCHLING_` instead of `GPTDIFF_`.**
  `PATCHLING_MODEL`, `PATCHLING_LLM_BASE_URL`, `PATCHLING_LLM_API_KEY`,
  `PATCHLING_FILTER_MODEL`, `PATCHLING_SMARTAPPLY_MODEL`,
  `PATCHLING_SMARTAPPLY_BASE_URL` and `PATCHLING_SMARTAPPLY_API_KEY` are the
  canonical names across the library, the CLI and the docs. The `GPTDIFF_`
  spellings from the project's gptdiff days keep working as legacy aliases:
  they are consulted when the `PATCHLING_` name is unset, and `PATCHLING_`
  always wins when both are set. The `gptdiff` / `gptpatch` command aliases
  are unchanged.

## 0.9.5 — 2026-11-09

### Fixed

- CLI apply commands aggregate per-file failures and exit 1 on failed or partial
  application, unsafe paths, and empty/invalid diffs. Successful files from a
  partial application remain on disk; inspect the reported paths before retrying.
- `patchling-apply --model` now selects the application model, with CLI >
  `GPTDIFF_SMARTAPPLY_MODEL` > default precedence. The main `patchling --model`
  continues to select diff generation; `--applymodel` selects application.
- Concurrent relevance-cache writers merge only dirty records into the latest
  committed file under a shared Node/Python local-filesystem coordination
  protocol. Failed flushes retain pending records. Only provably dead local
  POSIX owners can be reclaimed; Windows never signals other cache owners.

### Compatibility

- Cache JSON and cache keys remain version 1; no data migration is required.
  A persistent `<cache-path>.lock/` sidecar directory is added. Do not remove
  active claims or the directory while writers are running.
- Coordination requires all writers to implement the protocol. Published npm
  `patchling 0.3.1` and Python `patchling <=0.9.4` ignore the claims and may
  overwrite entries. Use a separate cache file for upgraded Python, or disable
  disk caching, while any older writer remains active. Stop existing writers
  before copying their cache. Merging the JS fix does not upgrade installed
  npm clients. See `CACHE_PROTOCOL.md` for recovery and filesystem limits.
- CLI failure status is intentionally stricter. Public in-memory `smartapply`
  return/error semantics, dependencies, and Python >=3.10 support are unchanged.

## 0.9.4

### Fixed

- **Default model is now `deepseek/deepseek-v4.1-flash-1017`.** `DEFAULT_MODEL` was `"deepseek-reasoner"`, which NanoGPT (the default `GPTDIFF_LLM_BASE_URL`) does not list. Requests to that model failed when `GPTDIFF_MODEL` was unset and no model was passed. This affected `generate_diff`, CLI diff generation and model-backed `smartapply` calls. Deterministic edits and file deletions made no model request. The new default is the October 17, 2026 snapshot of DeepSeek V4.1 Flash as listed on NanoGPT ($0.10 / $0.60 per 1M input / output tokens, 1M context). NanoGPT lists no non-Flash V4.1 model. It matches the JS package's `DEFAULT_MODEL` (which replaces the retired, HTTP 410 `xiaomi/mimo-v2.5-pro-ultraspeed`). Callers that pass `model` or set `GPTDIFF_MODEL` are unaffected. The `filter_relevant` default (`xiaomi/mimo-v2.6-flash`) is unchanged. The bench runner's fallback diff model follows the new default, and the docs that state the default (README env table, `docs/api.md`, `docs/cli.md`) are updated.
