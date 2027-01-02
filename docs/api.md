# Python API reference

Import public functions from `patchling`. The in-memory APIs take dictionaries mapping relative paths to text. They do not save the result. [File helpers](#working-on-disk) and CLI apply commands write to disk.

## build_environment

`build_environment(files_dict, *, token_budget=128_000, on_over_budget="warn", on_token_estimate=None, ...) -> str`

Serializes each file as a `File:` header, a `Content:` header and its text, in dictionary order. It estimates the complete environment, including headers and separators, at one token per four Unicode code points rounded up.

```python
from patchling import build_environment

files = {"calc.py": "def calc():\n    return 42\n"}
estimates = []
environment = build_environment(
    files, token_budget=32_000, on_over_budget="error", on_token_estimate=estimates.append
)
assert "File: calc.py" in environment
assert estimates == [(len(environment) + 3) // 4]
```

Above the budget, the default issues a `UserWarning` and returns the full environment. `"error"` raises `ValueError`. `token_budget=None` disables the limit. The callback runs before a warning or error. Reserve additional context for instructions, your goal and the response.

Pass `filter_relevant=True, task=goal` to run the [relevance filter](#filter_relevant) before serialization. Supply `decisions=[]` to collect its records, keeping a reference to the list. The builder forwards `filter_model`, `concurrency`, `cache`, `api_key`, `base_url`, `max_bytes`, `max_tokens`, `on_oversize`, `on_binary` and `skip_patterns`. For other filter options, call `filter_relevant` directly.

## openai_options

`openai_options(*, api_key=None, model="gpt-6-luna", reasoning_effort=None)` returns keyword arguments for one direct OpenAI operation. It pairs the supplied key or `OPENAI_API_KEY` with `https://api.openai.com/v1` and the selected model. Keep the returned dictionary private. A blank key raises `ValueError`. Calling the helper leaves your other provider settings unchanged.

```python
from patchling import build_environment, generate_diff, openai_options, smartapply

files = {"color.txt": "red\n"}
diff = generate_diff(build_environment(files), "Change red to blue",
                     **openai_options(model="gpt-6.3-astra", reasoning_effort="xhigh"))
preview = smartapply(diff, files, **openai_options(reasoning_effort="none"))
```

Generation sends the goal and files to OpenAI. A repair can make another paid request. The same options work with `filter_relevant`, `smartapply_detailed` and their asynchronous counterparts where available. Omitted effort leaves generation and repair at provider defaults, and relevance checks use their usual model-specific default. Use the string `"none"` to disable reasoning on models that support it.

## generate_diff

`generate_diff(environment, goal, model=None, temperature=1.0, max_tokens=None, api_key=None, base_url=None, prepend=None, anthropic_budget_tokens=None, images=None, *, reasoning_effort=None, timeout=None, on_token=None, on_usage=None, call_llm=None, openai_background=None) -> str`

Sends the environment and goal to the provider. It extracts the contents of fenced `diff` blocks in order, joining them with newlines. A response without such a block can return an empty string. Inspect the parsed targets and the text before applying. Generation never applies the patch.

```python
from patchling import build_environment, generate_diff, parse_diff_per_file

files = {"calc.py": "def calc():\n    return 42\n"}
diff = generate_diff(
    build_environment(files), "Rename calc to calculate", timeout=60,
    on_usage=lambda usage: print(usage["total_tokens"]),
)
if {path for path, _ in parse_diff_per_file(diff)} != {"calc.py"}:
    raise ValueError("Expected a patch for calc.py only")
print(diff)
```

- `model`, `api_key` and `base_url` override [configuration](installation.md#configuration) for this request. The default endpoint uses OpenAI-compatible chat completions. With the direct `https://api.anthropic.com` endpoint, generation and filtering use the Messages API. An OpenAI-compatible proxy that mentions Anthropic in its path stays on the configured host.
- `prepend` adds instructions to the system prompt. HTTP(S) URLs are literal text in the library. Passing an existing local file path is deprecated and still reads it with a warning. Prefer `Path("guide.txt").read_text(encoding="utf-8")`.
- `images` takes image file paths. The library reads each file and sends base64 data with the prompt. Choose a model that accepts images.
- For GPT-6 models at `https://api.openai.com/v1`, Patchling omits temperature and sends `max_tokens` as `max_completion_tokens`. That limit includes reasoning tokens. Other providers keep their own request format.
- `max_tokens` limits output. The OpenAI-compatible client omits it by default. Direct Anthropic generation defaults to 32,000 tokens and accepts `anthropic_budget_tokens` for thinking.
- `timeout` is in seconds per request. Generation retries HTTP 429 and 5xx up to three times with exponential backoff starting at 1.5 seconds. A numeric `Retry-After` can override the delay up to 30 seconds.
- `on_token` receives raw text deltas for an OpenAI-compatible stream. Anthropic requests are non-streaming. Use the returned diff for edits because partial text can arrive before an error.
- `on_usage` receives a dictionary with `prompt_tokens`, `completion_tokens` and `total_tokens` after generation. Missing counts can be zero.
- `call_llm` injects a transport. It receives keyword arguments for `api_key`, `base_url`, `model`, `messages`, `max_tokens`, `temperature` and `budget_tokens`, plus `reasoning_effort`, `timeout` and `on_token` when supplied. `api_key` is `None` unless you pass one, since a key from the environment goes only to the built-in client. Return a chat completion object or dictionary with `choices[0].message.content` and optional `usage`. See the [offline example](https://github.com/255BITS/patchling-py/blob/main/examples/usage_example.py).

- `openai_background` submits one OpenAI proposal that you can [read again after an interruption](#reconnect_openai_diff).

## reconnect_openai_diff

*Needs 0.10.0 or newer.*

`reconnect_openai_diff(response_id, *, api_key, base_url, completion_window="soonest", timeout=None) -> dict`

A long OpenAI proposal can outlive your process. Save its ID when OpenAI
accepts it. You can then read the result later without paying for a second one.

```python
from patchling import generate_diff, openai_options, reconnect_openai_diff

def propose(environment, goal, save_private_id):
    return generate_diff(
        environment, goal, **openai_options(model="gpt-6.3-astra"),
        openai_background={"on_accepted": save_private_id},
    )

def recover(saved_id):
    return reconnect_openai_diff(saved_id, **openai_options())["diff"]
```

`on_accepted` is your own function. Patchling calls it with the ID before the
first poll. If it raises, Patchling stops waiting and passes the error on.
It must be a regular function, not an `async` one.

- `openai_background={}` is enough to submit and poll. Add `"completion_window": "2h"` or `"8h"` for the slower [completion windows](cli.md#unattended-proposals).
- `timeout` limits the whole wait in seconds, for both functions, even if a reply arrives slowly. The default is 30 minutes plus the window.
- Both functions need `api_key` and the OpenAI `base_url`, as `openai_options` returns them. They never fall back to `PATCHLING_LLM_API_KEY`. `generate_diff` also needs `model`, and cannot combine this option with `call_llm` or `on_token`.
- The result holds `diff`, `prompt_tokens`, `completion_tokens` and `total_tokens`. An empty `diff` means that the reply had no usable patch. Count the tokens once per generation, not once per read.

`reconnect_openai_diff` only sends GET requests. Store the goal, the model and
hashes of the input files next to the ID. Patchling cannot tell which prompt
an ID belongs to. Compare the hashes with the current files before you apply
the diff. Treat the ID as private. The `httpx` library logs request addresses,
which contain it, at level `INFO`. OpenAI keeps the response
[only for a limited time](https://developers.openai.com/api/docs/guides/background).

A `BackgroundError` has a stable `code`. Its message never contains the ID.

| Code | Meaning |
| --- | --- |
| `background_pending` | The wait ended first. Reconnect later |
| `background_unavailable` | OpenAI does not know the ID (HTTP 404). Check that the key belongs to the same account |
| `background_expired` | The response is gone (HTTP 410) |
| `retrieval_failed` | The read was refused, or the reply had another ID, no clear status or no readable output. Keep the saved ID |
| `submission_uncertain` | The submission got no usable reply, or HTTP 408 or a redirect. A paid proposal may be running. Check provider history |
| `background_submission` | OpenAI answered the submission with a server error |
| `submission_rejected` | OpenAI refused the request |
| `id_not_saved` | `on_accepted` returned a coroutine, so nothing was saved |
| `invalid_response_id`, `missing_provider_key`, `missing_model`, `unsupported_provider` | Nothing was sent. Correct the argument |

A failed, cancelled or incomplete proposal, or one without usable text, raises
`IncompleteCompletionError`. Only then, and after `background_expired`, can you
delete the ID of an unread proposal.
JavaScript has the same feature as `openAIBackground.onAccepted` and
`reconnectOpenAIDiff`, Rust as `openai_background_with_checkpoint` and
`reconnect_openai_background`. There is no asynchronous version in Python.

## Swap runtimes

Use the first row if you may switch languages. It gives the same files or the
same error code in all three. The [executor contract](https://github.com/255BITS/patchling/blob/main/docs/executor-contract.md) has the exact rules.

| | JavaScript | Python | Rust |
| --- | --- | --- | --- |
| **Portable.** Offline, all or error | `applyAnchored(diff, files)` | `apply_anchored(diff, files)` | `apply_anchored(diff, &files)` |
| **Preview.** Same rules, per-hunk reasons | `planAnchored(diff, files)` | `plan_anchored(diff, files)` | `plan_anchored(diff, &files)` |
| **Partial.** Offline, applies each hunk that fits | `applyPartial(diff, files)` | `apply_partial(diff, files)` | Not available |
| **Strict.** Offline, differs by language | `applyDiff(files, diff)` returns `{ changed, files }` | `apply_diff(directory, diff)` **writes to disk**, returns `bool` | `apply_diff(diff, &files)` returns `Result` |
| **Smart.** Looser local repairs | `smartapply(diff, files)` calls a **paid model** if no local match, unless `localOnly` is set | `smartapply(diff, files)` calls a **paid model** if no local match, unless `local_only` is set | `smartapply(diff, &files)` never calls a model |

Errors carry the shared `code` since Python 0.9.10 and JavaScript 0.3.7.

## apply_anchored

`apply_anchored(diff_text, files) -> dict[str, str]` replays unified hunks
entirely in memory, without a provider. It returns a fresh map or raises
`PatchError`, a `ValueError`. `files` can be any mapping. Repeated sections see the preceding result. A wrong line
number or count is recoverable when the body identifies a unique ordered
span. An edit already present between exact anchors is a no-op.

```python
from patchling import apply_anchored

snapshot = {"steps": "start\nready\n// Keep this note.\nold\nfinish\n"}
change = "--- a/steps\n+++ b/steps\n@@ -90,4 +90,5 @@\n start\n ready\n-old\n+new\n finish\n"
updated = apply_anchored(change, snapshot)
assert updated["steps"] == "start\nready\n// Keep this note.\nnew\nfinish\n"
assert "old" in snapshot["steps"]
```

A `PatchError` has a stable `code`, shared with the JavaScript and Rust
packages. The message can change. `path` is the affected file or `None`.
For an unresolved hunk, `reason`, `section` and `hunk` identify it.

| Code | Meaning |
| --- | --- |
| `invalid_patch` | The proposal is malformed, unsupported or contains no edit |
| `unsafe_path` | The path is absolute, leaves the project or enters a `.git` directory |
| `missing_file` | The edited file is not in the map |
| `already_exists` | A creation meets different existing text |
| `incomplete_deletion` | A deletion does not account for the whole file |
| `no_match` | The expected text is absent |
| `ambiguous` | Several places or files fit |

The [contract](https://github.com/255BITS/patchling/blob/main/docs/executor-contract.md#matching) explains how a label or `*** End of File`
selects one of several copies.

See [matching limits](recovery.md#what-can-match) for the exact deletion,
comment and postimage rules. The [CLI](recovery.md) handles checkpoints,
filesystem checks and validator processes.

## plan_anchored

Use `plan_anchored(diff_text, files) -> AnchoredPlan` to inspect a partial
proposal offline. Each complete file appears in `plan.files`. Paths in
`plan.pending` retain their original contents there. The separate
`plan.staged` map shows what the matched hunks would do inside those files.
Both maps contain source text. Keep them private.

`plan.hunks` lists update decisions without the text. Read `section`,
`hunk`, `ranges`, `candidates`, `method`, `reason` and the source and
staged coordinates as in the [CLI receipt](recovery.md#read-the-receipt).
Each entry is a `HunkDecision`. Coordinates that do not apply are absent.
An unresolved hunk blocks later sections for that file. A malformed
proposal or conflicting file operation raises `PatchError`.

```python
from patchling import plan_anchored

source = {"labels": "start\nLoad\nmenu\nLeave\nend\n"}
diff = ("--- a/labels\n+++ b/labels\n@@ -1,2 +1,3 @@\n start\n Load\n+Save\n"
        "@@ -3,3 +4,3 @@\n menu\n-Exit\n+Quit\n end\n")
plan = plan_anchored(diff, source)
assert plan.pending == ["labels"] and plan.files == source
assert plan.hunks[1]["reason"] == "deletion_mismatch"
assert plan.hunks[1]["source_line"] == 4
assert plan.staged["labels"] == "start\nLoad\nSave\nmenu\nLeave\nend\n"
```

To apply a patch or list the hunks that do not fit:

```python
from patchling import PatchError, apply_anchored, plan_anchored

def apply_or_explain(diff, files):
    try:
        return apply_anchored(diff, files), None, []
    except PatchError as exc:
        hunks = []
        if exc.code in ("no_match", "ambiguous"):
            try:
                hunks = [hunk for hunk in plan_anchored(diff, files).hunks if hunk["reason"]]
            except PatchError:
                pass  # A SEARCH block, or a problem in a later file, refuses the plan too.
        return None, exc, hunks

files = {"app.ini": "host = a\nport = 80\n"}
diff = "--- a/app.ini\n+++ b/app.ini\n@@ -1,2 +1,2 @@\n host = a\n-port = 90\n+port = 8080\n"
updated, error, hunks = apply_or_explain(diff, files)
assert updated is None and error.code == "no_match"
assert (hunks[0]["reason"], hunks[0]["source_line"]) == ("deletion_mismatch", 2)
```

After reviewing the conflict, resolve it against the original input map
and plan the same diff again. A complete `Quit` block between `menu` and
`end` satisfies the second hunk. Starting from the original map avoids
replaying additions on top of a partial preview.

## apply_partial

`apply_partial(diff_text, files, *, accept=None) -> PartialResult` applies every
hunk that fits and reports on each one. It works offline and never changes `files`.
Available since 0.10.0.

```python
from patchling import apply_partial

files = {"game.py": "speed = 1\nlives = 3\n"}
reply = """--- a/game.py
+++ b/game.py
@@
-speed = 1
+speed = 2
@@
-score = 0
+score = 9
"""
partial = apply_partial(reply, files)
assert partial.files["game.py"] == "speed = 2\nlives = 3\n"
assert [hunk.status for hunk in partial.hunks] == ["applied", "refused"]
assert partial.hunks[1].reason == "no_anchor"
if partial.refused_patch:
    print("These edits did not fit. Correct them:", partial.refused_patch, sep="\n")
```

| If a hunk does not fit | Use |
| --- | --- |
| Keep the others, and show the rest to a person or a model | `apply_partial` |
| Change nothing and raise an error | `apply_anchored` |
| Let a paid model repair it | `smartapply` |

`hunks` is empty if the reply has no edit. `refused_patch` holds the refused hunks
as a patch for the returned files, or an empty string. Each entry of `hunks` is a `HunkReport` with `path`, `index`, `text`,
`status`, `method`, `line`, `declared`, `offset`, `places`, `names`, `code`, `reason`
and `message`. `places` lists every line where the hunk could go, so you can let the
user choose if there are several.

`accept` lists the ways in which a hunk may differ from the file. The default is
`["whitespace", "names", "context"]`. Use `["whitespace"]` to accept only exact lines
and other spacing, or `[]` for exact lines only. Add `"line_number"` for inserted
lines that only their line number can place.
[All fields, methods and reasons](https://github.com/255BITS/patchling/blob/main/docs/executor-contract.md#apply-what-fits)

## smartapply

`smartapply(diff_text, files, model=None, api_key=None, base_url=None, max_tokens=None, *, reasoning_effort=None, timeout=None, concurrency=8, anchored_context=False, local_only=False) -> dict[str, str]`

`anchored_context=True` also enables comment recovery and full postimage
checks in `smartapply_detailed` and `asmartapply`. These APIs can still
adapt identifiers and request repairs.

Since 0.10.0, `local_only=True` never asks a model, in any of the three functions. An edit that
no local step can place raises `SmartApplyError` with the code `no_match` or
`ambiguous`. In `smartapply_detailed` only its file fails.

Returns a new dictionary. Untouched files remain in the map. Repeated sections for the same path run in order, each reading the previous result. Different paths may run concurrently, up to `concurrency`, a positive integer.

The local matcher handles exact hunks and some context and identifier changes. For a remaining unresolved unified hunk, repair can send the file or an excerpt and the patch to an OpenAI-compatible endpoint. `max_tokens` for repair is sized from the input when omitted. `timeout` applies to each provider request. A successful result can still be wrong for your goal, so compare actual contents.

### Create, change and delete files

This example is fully local. The delete hunk matches every line of `old.py`, including its quotes.

```python
from patchling import smartapply

files = {
    "utils.py": "def calc():\n    return 42\n",
    "old.py": "def deprecated():\n    print('Remove me')\n",
    "keep.txt": "unchanged\n",
}
diff = """--- /dev/null
+++ b/new.py
@@ -0,0 +1 @@
+from utils import calculate
--- a/utils.py
+++ b/utils.py
@@ -1,2 +1,2 @@
-def calc():
+def calculate():
     return 42
--- a/old.py
+++ /dev/null
@@ -1,2 +0,0 @@
-def deprecated():
-    print('Remove me')
"""
updated = smartapply(diff, files)
assert updated == {
    "new.py": "from utils import calculate\n",
    "utils.py": "def calculate():\n    return 42\n",
    "keep.txt": "unchanged\n",
}
assert "old.py" in files
```

- A creation using `--- /dev/null` cannot replace differing content in a populated file. A replay that would create the same text leaves it intact.
- A deletion using `+++ /dev/null` with hunks must remove the **complete** existing file. A stale or partial deletion fails. Deleting a missing path is harmless. Include hunks when you want the original text checked.
- Local matching preserves untouched rows and their endings. Replacements inherit nearby line endings unless an LF-framed Git hunk supplies explicit carriage returns. Use Git’s final-newline marker when needed.
- Git-quoted UTF-8 paths are supported. Binary Git patches, explicit Git rename/copy operations and conflicting headers are rejected. For an identifier rename, supply ordinary text edits.
- A missing `---` before `a/path` can be recovered when `+++ b/path` and a hunk follow. If the file has renamed a name since the patch was made, added lines follow the new name, but only if the old lines at that place show it. Explicitly replacing an identifier wins over that. References outside the changed lines stay untouched. Run your project checks to catch any references the proposal missed.
- These edits fail without a model request: one for a file that is not in `files` (`missing_file`), one whose added lines may already be there (`ambiguous`), and [a reply that stops in the middle of an edit](https://github.com/255BITS/patchling/blob/main/docs/executor-contract.md#incomplete-replies) or a whole file with a comment such as `# ... rest of the file unchanged ...` (`invalid_patch`).
- If the old lines of a hunk occur more than once, its line number has to name one of these places. Otherwise the model is asked.
- Aider-style [SEARCH/REPLACE and whole-file blocks](examples/basic.md#search-and-replace) run locally. Missing or ambiguous search text raises `SmartApplyError`.

### Error handling

`SmartApplyError` indicates an edit refusal, including an unsafe model rewrite. For a parseable hunk, the checks reject omitted edits and changes to unrelated lines. They excuse one deleted line that the file never had, if the rest of the patch is exact. An empty or drastically shortened rewrite of a nonblank file can also fail. Provider exceptions such as authentication failures or timeouts propagate. The caller's original dictionary stays unchanged.

A patch refused locally also sets `exc.code` and `exc.path` to the [`PatchError` values](#apply_anchored). Both are `None` for a rejected model reply. `smartapply` refuses unsafe paths unless the path is already a key of `files`. It never edits inside a `.git` directory.

The first failed file stops new repairs in `smartapply`. Already running requests can finish before the exception reaches you. Set `concurrency=1` to limit this to one request at a time.

`IncompleteCompletionError` covers provider truncation, filtering, explicit errors, cancellations, tool requests, unfinished streams or text arriving after the terminal choice. It also covers Anthropic stop reasons `max_tokens`, `model_context_window_exceeded`, `pause_turn`, `tool_use` and `refusal`. Discard any partial text.

For an incomplete generation, `exc.token_usage` holds the provider's reported counts in a tuple of input, output and total tokens. A zero can mean the count was unavailable. In particular, a stream can close before the usage message arrives. As before, `on_usage` runs only for completed replies.

An empty or unrecognized diff can produce a fresh copy with no edits. Check `parse_diff_per_file(diff)` or the actual before/after maps if a change is required.

## smartapply_detailed

Accepts the same arguments as `smartapply`. Its `SmartApplyDetailedResult` contains `files` and a `results` list of `SmartApplyFileResult` records, one per path in first-appearance order. Each record has `path`, `status`, `error` and `code`. The error is `None` on success. `code` is set when the patch was refused locally. Parsing or argument errors may still raise before file processing.

An ordinary per-file failure leaves other repairs eligible. HTTP 401, 402 or 403 stops new repair requests for this batch. Local edits still run. Check the `error` of each failed path to see which requests were skipped.

| Status | Meaning |
| --- | --- |
| `clean` | Applied locally without adaptation |
| `adapted` | Used local recovery |
| `llm` | Accepted a model rewrite |
| `deleted` | Omitted the path from the result |
| `failed` | Kept the original content or left a missing path absent, even if an earlier section had succeeded |

```python
from patchling import smartapply_detailed

files = {"one": "old\n", "two": "old\nkeep\n"}
diff = """--- a/one
+++ b/one
@@ -1 +1 @@
-old
+new
--- a/two
+++ /dev/null
@@ -1 +0,0 @@
-old
"""
result = smartapply_detailed(diff, files)
assert [item.status for item in result.results] == ["clean", "failed"]
assert result.files == {"one": "new\n", "two": "old\nkeep\n"}
assert result.results[1].error
```

## Asynchronous API

`agenerate_diff`, `asmartapply` and `afilter_relevant` return the same kinds of results as their synchronous counterparts. Use async functions for an injected generation or relevance `call_llm` and relevance `sleep`. Generation callbacks `on_token` and `on_usage` are ordinary functions.

```python
import asyncio
from patchling import agenerate_diff, asmartapply, build_environment

async def recorded_response(**request):
    content = "```diff\n--- a/title.txt\n+++ b/title.txt\n@@ -1 +1 @@\n-tea\n+Tea\n```"
    return {"choices": [{"message": {"content": content}, "finish_reason": "stop"}]}

async def edit():
    files = {"title.txt": "tea\n"}
    diff = await agenerate_diff(
        build_environment(files), "Capitalize the title", call_llm=recorded_response
    )
    return await asmartapply(diff, files, concurrency=2)

assert asyncio.run(edit()) == {"title.txt": "Tea\n"}
```

Inside a running event loop, use `await edit()` directly. Replace the recorded response by omitting `call_llm` to contact your configured provider. `asmartapply` opens a provider client only when local application needs repair.

## transform

`transform(files, goal, *, verify, max_rounds=3, generate=None, apply=None) -> TransformResult`

Runs generation, in-memory application and a synchronous verifier. The verifier receives a copy of the latest candidate. Return `True` or `None` to pass. To request another attempt, return `False` or a diagnostic string, or raise an exception.

Each retry uses the original goal, latest failure and current files. `SmartApplyError` retries from the last applied map. Provider errors propagate. `max_rounds` must be a positive integer. `generate` and `apply` are dictionaries of options for the two calls.

`TransformResult.files` contains the last applied candidate, even if `verified` is false. Check `verified` before using the result. The `log` contains `TransformRound` records with `round` (starting at 1), `diff` and `error`. See the [two-round offline example](examples/automation.md).

## filter_relevant

`filter_relevant(files, task, model=None, concurrency=8, cache=None, *, ...) -> FilterRelevantResult`

Each eligible path and its text or preview go to a model with the task. The default chat provider uses the same `api_key` and `base_url` settings as generation, with a separate `PATCHLING_FILTER_MODEL`. An uncached model check requires a nonblank key, even with an injected transport. Pass a dummy `api_key` with your offline test client.

| Keyword | Default and behavior |
| --- | --- |
| `max_bytes` / `max_tokens` | 200,000 bytes and 12,000 estimated input tokens per file. `None` disables the respective limit |
| `on_oversize` / `on_binary` | `"truncate"` and `"exclude"`. `"include"` or `"exclude"` bypasses inference. `"truncate"` sends a prefix or a redacted binary preview |
| `api` / `threshold` | `"chat"` by default. Set `api="decisions"` to keep scores at or above `threshold` (default 0.10). |
| `max_output_tokens` | 1,024 per chat check |
| `reasoning_effort` | `"none"` for `tencent/hy4-flash`, `xiaomi/mimo-v2.6-flash` and `xiaomi/mimo-v2.6-pro`, `"low"` for other IDs. Pass a string to override, or `None` to omit |
| `skip_patterns` | `DEFAULT_SKIP_PATTERNS` covers lockfiles, build outputs and minified files. Pass `()` to disable or supply replacement globs |
| `max_attempts` / `retry_backoff` | 3 attempts, exponential backoff starting at 0.5 seconds for transient errors |
| `timeout` | Seconds per attempt, omitted by default |
| `sleep` / `call_llm` | Optional retry delay and transport hooks |

`result.files` keeps selected files in input order. A retained truncated file contributes its original text to the next stage. Apply the final patch to your complete original map to preserve other files. `result.decisions` records `path`, `decision`, `reason`, `raw`, `tokens`, `cached`, `skipped_reason`, `error` and `failed_open`. Inspect `result.failed_open` to identify files included because a check failed.

### OpenAI Decisions

```python
from patchling import filter_relevant

files = {"color.txt": "red\n", "shape.txt": "circle\n"}
goal = "Change the color from red to blue"
result = filter_relevant(files, goal, api="decisions", threshold=0.1, cache="scores.json")
print(list(result.files))
for d in result.decisions:
    print(d.path, d.probability, d.decision)
```

Both sync and async filters accept `api="decisions"`. This sends one `relevant` predicate per eligible file to `https://api.openai.com/v1/decisions` using GPT-6 Luna. Provide an OpenAI `api_key` or set `OPENAI_API_KEY`. A different model or endpoint, an explicit reasoning effort, or a custom output limit raises `ValueError`. The default timeout is 60 seconds per attempt. A custom `call_llm` receives the Decisions request body as keyword arguments plus any explicit timeout and returns a decoded response dictionary.

Each valid score is cached separately from chat. A new threshold in [0, 1] reuses the score. Lower values favor recall. An invalid probability, a refusal or a failed request keeps the file uncached. A score estimates relevance and can miss dependencies. Inspect it on examples from your project.

### Chat contract (prompt v4)

`result.rejected_status` records HTTP 401, 402 or 403. These responses stop new checks in the current batch. Requests already in flight can finish. The result marks unchecked paths as uncertain and leaves them uncached, so you can retry after correcting the account issue.

- A leading standalone `yes` or `no`, including supported quotes or Markdown wrappers, counts as a decision. An empty, malformed or incomplete response or exhausted request includes the file and is never cached. Missing credentials can raise before checks start.
- If a provider rejects `reasoning_effort`, the filter can retry once without it. Cache keys distinguish the literal string `"none"` from an omitted parameter. A fallback record may satisfy the same rejected setting.
- The default cache lasts one call. Use a `RelevanceCache` to reuse decisions in memory, a path to persist them, or `False` to disable caching. Cache keys hash length-prefixed UTF-8 fields for prompt version, model, output limit, effort actually sent, task, path, mode, preview note and exact body sent. Read failures count as misses. Write errors are logged. See the [cache protocol](https://github.com/255BITS/patchling-py/blob/main/CACHE_PROTOCOL.md) before sharing a file across runtimes.
- Globs are case-insensitive. `**` crosses directories and `*` stays within a directory. Ignored paths are excluded before decoding. Valid UTF-8 retains its BOM. An incomplete trailing sequence can preserve a valid prefix. Other invalid bytes or NUL trigger the binary policy. `on_binary="include"` may return raw bytes. Convert or remove them before building a text environment.
- Input estimates use four Unicode code points per token, rounded up. Truncation respects full code points. See the [shared fixtures](https://github.com/255BITS/patchling-py/blob/main/tests/fixtures/parity/relevance.json) and [filtering example](examples/advanced.md).

## Working on disk

| Function | Behavior |
| --- | --- |
| `load_project_files(project_dir, cwd)` | Returns a list of path/text pairs. Directory scanning uses patterns in `cwd/.gitignore` and `cwd/.gptignore` plus built-in exclusions. Patchling normalizes parent components before matching rules and refuses ambiguous link paths. Pass `exclude_paths=[absolute_path, ...]` to omit specific files or directories before reading. Relative exclusions use the process working directory |
| `save_files(files_dict, target_directory)` | Writes each supplied relative path as UTF-8 and creates directories as needed. Existing targets are overwritten. Omitted paths remain on disk. Patchling checks for a blank directory, path conflicts, symbolic links as file targets and multiple hard links before writing |
| `apply_diff(project_dir, diff_text)` | Tries a local patch directly on disk with no model. Returns `True` when at least one path changed or `False` on no change or a rejected patch. I/O errors can raise |

The disk applier checks hunk positions and validates edits before starting writes. It then checks that every target is writable. If a later write still fails, Patchling restores the files it already changed and raises the error. The message names any file it could not restore. `save_files` does the same. A crash during writes can still leave partial changes. Use [a disposable directory](examples/basic.md#write-a-reviewed-snapshot) for review. The CLI has [different repair behavior](patchling-apply.md).

## Building blocks

- `parse_diff_per_file(diff_text)` returns `(path, patch)` pairs in first-appearance order, grouping repeated sections. Conflicting headers or unsupported Git operations can raise `ValueError`. `extract_diff_blocks(text)` returns the contents of `diff` fences.
- `color_code_diff` formats terminal output. `strip_think_tags` and `swallow_reasoning` handle reasoning preambles. `strip_bad_output(updated, original)` unwraps a rewritten file.
- `call_llm` performs a chat completion. `call_llm_for_diff` returns the raw response after reasoning removal, the extracted diff and three usage counts.
- `get_env` checks `set_env` overrides before the process environment. Pass `None` to `set_env` to clear an override. `resolve_api_key` and `resolve_base_url` prefer explicit arguments. `DEFAULT_MODEL` and `DEFAULT_BASE_URL` expose built-in defaults. See [configuration](installation.md#configuration).
