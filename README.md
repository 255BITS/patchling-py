# Patchling for Python

Patchling applies the edits a language model wrote, offline, including edits with wrong line numbers and sloppy context.

It is for people writing their own agent or editor. Pass it the model's diff and a dictionary of paths to text. You get a new dictionary back, and your files stay as they are until you save the result. If an edit does not fit, `apply_anchored` gives an error. Patchling reads unified diffs, `*** Begin Patch` envelopes and SEARCH/REPLACE blocks. The same library exists in [JavaScript and Rust](https://github.com/255BITS/patchling).

[Which function to call](#which-function-to-call) · [How it compares](#how-it-compares) · [Quickstart](https://github.com/255BITS/patchling-py/blob/main/docs/quickstart.md) · [Python API](https://github.com/255BITS/patchling-py/blob/main/docs/api.md) · [CLI](https://github.com/255BITS/patchling-py/blob/main/docs/cli.md) · [Coding agents](https://gptdiff.255labs.xyz/agents/) · [Examples](https://github.com/255BITS/patchling-py/tree/main/examples/) · [Documentation site](https://gptdiff.255labs.xyz/)

## Try it

On Python 3.10 or newer, run `python -m pip install --upgrade patchling`. This guide covers 0.10.1. Check your installation with `patchling --version`.

This example needs no API key.

```python
from patchling import apply_anchored, smartapply

files = {"settings.py": "DEBUG = False\nTIMEOUT = 10\nRETRIES = 3\n"}

# The model got the line number and both row counts wrong.
diff = """--- a/settings.py
+++ b/settings.py
@@ -40,9 +40,9 @@
 DEBUG = False
-TIMEOUT = 10
+TIMEOUT = 30
 RETRIES = 3
"""
updated = apply_anchored(diff, files)
assert updated["settings.py"] == "DEBUG = False\nTIMEOUT = 30\nRETRIES = 3\n"

# Now a context line is wrong too. apply_anchored refuses this. smartapply recovers it.
sloppy = diff.replace("DEBUG = False", "DEBUG = True")
recovered = smartapply(sloppy, files, api_key="")  # Empty key: no model call
assert recovered == updated
```

From the checkout, run `python examples/usage_example.py` to see a two-file edit with a recorded model response. It exercises diff extraction, path checks and application, then verifies both results without network access.

## Which function to call

Start with the first row. Move to the third if it refuses too many edits and you check the result.

| | Python | JavaScript | Rust |
| --- | --- | --- | --- |
| **Apply.** Offline, refuses an ambiguous edit | `apply_anchored(diff, files)` | `applyAnchored(diff, files)` | `apply_anchored(diff, &files)` |
| **Preview.** Same rules, a reason for each hunk | `plan_anchored(diff, files)` | `planAnchored(diff, files)` | `plan_anchored(diff, &files)` |
| **Recover more.** Offline, can edit the wrong place | `smartapply(diff, files, api_key="")` | `smartapply(diff, files, { apiKey: '' })` | No, see below |
| **Ask a model** if there is no local match. Sends code and can cost money | `smartapply(diff, files)` with a key | `smartapply(diff, files)` with a key | No |
| **Apply what fits.** Offline, reports on every hunk. Since 0.10.0 and 0.4.0 | `apply_partial(diff, files)` | `applyPartial(diff, files)` | No |
| **Strict.** Offline, differs by language | `apply_diff(directory, diff)` **writes to disk**, returns `bool` | `applyDiff(files, diff)` returns `{ changed, files }` | `apply_diff(diff, &files)` returns `Result` |

The first two rows give the same files or the same error code in all three languages. The [executor contract](https://github.com/255BITS/patchling/blob/main/docs/executor-contract.md) has the exact rules. Rust has a `smartapply(diff, &files)` too, but it is not a step up from `apply_anchored`. It needs exact row counts and repairs only one kind of stale context. Of the 200 recorded patches below it applied 68, against 83 for `apply_anchored`. It can edit the wrong place too.

Errors carry the shared `code` since Python 0.9.10 and JavaScript 0.3.7.

### What each one promises

**`apply_anchored` refuses ambiguous edits.** If an edit fits two places you get an error, even when its line number points at one of them. It corrects line numbers. It corrects row counts too, except below a Git `index` line such as `index 1234567..89abcde`. Otherwise the quoted lines must match your file, with [a few narrow exceptions](https://github.com/255BITS/patchling/blob/main/docs/executor-contract.md#matching). One refused edit refuses the whole patch.

**`smartapply` recovers more but can edit the wrong place.** If the removed line occurs only once, it can edit that line even if the diff quotes [another function or section](https://github.com/255BITS/patchling/blob/main/docs/alternatives.md#context-from-another-function). It can also choose the nearest of several copies, or adapt names in the new lines to match your file.

With an empty key it applied 163 of 200 recorded model patches exactly, returned no wrong file and raised an error for the other 37. `apply_anchored` applied 83 and refused 117. Expect less on your own files. The engine was tuned on these patches, and patches with an unclear target were left out of the set. JavaScript 0.3.6 and Python 0.9.9 apply 67 of them with `apply_anchored`, and their `smartapply` edits the first copy under a bare `@@`. [How this was measured](https://github.com/255BITS/patchling/blob/main/docs/alternatives.md#patchling-on-the-recorded-patches)

**An empty key keeps `smartapply` local.** `api_key=""` is a supported mode since 0.9.7. No request is sent, even if a key is configured. An edit without a local match raises a `ValueError` that asks for a key. `smartapply_detailed` takes the same option, marks that file `failed` and keeps the others. Review files marked `adapted` first, since a local repair was needed and the edit may be in the wrong place. `clean` is not proof either. An edit that fits two places can be `clean` at the nearest one.

All of them compare text only. Look at the result and run your tests before you save it.

## How it compares

Other tools do this job well in many cases. Sources were checked on January 1, 2027. [The checks behind this table](https://github.com/255BITS/patchling/blob/main/docs/alternatives.md)

| Alternative | Choose it when | What differs |
| --- | --- | --- |
| [`git apply`](https://git-scm.com/docs/git-apply) | The patch came from Git, or you need renames, binary files or a three-way merge | By default it refuses context that does not match and row counts that are too large. If the counts are too small, it can [drop the rest of the edit and still report success](https://github.com/255BITS/patchling/blob/main/docs/alternatives.md#git-with-other-options). `--recount` with `-C1` or `-C0` recovers many model patches too. `-C0` ignores the context. |
| Whole-file rewriting | Files are short | There is no patch to fit. The model has to return every line, which [Aider's docs](https://aider.chat/docs/more/edit-formats.html) call slow and costly, and it can change other lines. We have not measured models that write their own edits this way. |
| Search-and-replace tools, such as [Claude's text editor tool](https://platform.claude.com/docs/en/agents-and-tools/tool-use/text-editor-tool) | Your model copies the old text exactly | The old text must match exactly, including spaces. Your code has to check that it occurs once. Patchling also reads SEARCH/REPLACE blocks. |
| [OpenAI's `apply_patch`](https://developers.openai.com/api/docs/guides/tools-apply-patch) with the Agents SDK helper `apply_diff` | You use OpenAI models through that SDK | The helper tolerates only whitespace differences. If a hunk under a bare `@@` fits two places, [it edits the first](https://github.com/255BITS/patchling/blob/main/docs/alternatives.md#one-edit-two-places). `apply_anchored` refuses it. |
| [mpatch](https://github.com/romelium/mpatch) | You want a command, a Rust library or Python bindings with adjustable fuzziness | The closest alternative, also offline. By default it accepts a place that is 70% similar and lets the line number choose between equal copies. `smartapply` can accept less. mpatch also expands `... existing code ...` in SEARCH/REPLACE blocks. We have not published a comparison on the same patches. |
| Hosted fast-apply models, such as [Morph](https://docs.morphllm.com/models/apply) and [Relace](https://docs.relace.ai/docs/instant-apply/quickstart) | Your model writes shortened snippets with `// ... existing code ...` | Your code goes to a service that [charges per token](https://openrouter.ai/morph/morph-v3-fast). Patchling cannot expand such snippets. We have not measured either service. |

### When not to use Patchling

- Your coding agent already edits files reliably. You do not need a second tool.
- Your model writes shortened snippets. Patchling reads a code block with a path as the whole file, so `// ... existing code ...` would replace the code it stands for. mpatch expands such comments in SEARCH/REPLACE blocks, and hosted fast-apply models expand them too.
- You need renames, binary patches or file modes. Patchling refuses the first two and ignores modes.
- You want proof that an edit is right. Patchling only compares text, and `smartapply` can edit the wrong place.

## Choose an API

| Task | Entry point |
| --- | --- |
| Limit the generation prompt | `build_environment(files, token_budget=32_000, on_over_budget="error")` |
| Select relevant files with a model | `filter_relevant(files, goal)` returns selected files and per-file decisions |
| Generate a proposal | `generate_diff(environment, goal)` returns the contents of fenced diff blocks |
| Apply a proposal in memory | `smartapply(diff, files)` returns a new map or raises on failure |
| Inspect successes and failures separately | `smartapply_detailed(diff, files)` keeps failed paths at their original state |
| Use asynchronous model calls | `agenerate_diff`, `asmartapply` and `afilter_relevant` |
| Retry with feedback, up to a round limit | `transform(files, goal, verify=check, max_rounds=3)` |
| Apply to disk without a model | `apply_diff(project_dir, diff)` validates local matches before writing |
| Read or write a snapshot | `load_project_files(project_dir, cwd)` returns a list of path/text pairs. `save_files(files, directory)` writes supplied relative paths and leaves omitted files alone |

Each section for a path sees the preceding result. Explicit creation cannot replace a populated file with different text. A deletion hunk must match the entire original. See [what is refused](https://github.com/255BITS/patchling/blob/main/docs/executor-contract.md#accepted-formats), such as renames and binary patches. For exact SEARCH/REPLACE edits, see [basic examples](https://github.com/255BITS/patchling-py/blob/main/docs/examples/basic.md). For provider failures and refusals, see the [API reference](https://github.com/255BITS/patchling-py/blob/main/docs/api.md).

The relevance filter sends each eligible file or preview to the provider. A failed check keeps that file in the selection. Filtering may cost more tokens overall. On [one Flask task](https://github.com/255BITS/patchling-py/tree/main/bench/relevance/#flask-routes-fixture), prompt version 3 kept all 3 edit targets in 19 of 224 files, using 1.031× the tokens of the full-tree prompt. Apply to the **full** original map to keep omitted paths. Read the [cache protocol](https://github.com/255BITS/patchling-py/blob/main/CACHE_PROTOCOL.md) before sharing a cache with older Python or Node clients.

## Generate a patch

Set `PATCHLING_LLM_API_KEY` for [NanoGPT](https://nano-gpt.com/api) or configure an OpenAI-compatible endpoint with `PATCHLING_LLM_BASE_URL` and its own model ID. This example sends both files and the goal to the provider. Keep credentials and private files out of the input.

```python
from patchling import build_environment, generate_diff, parse_diff_per_file, smartapply

files = {"settings.py": "TIMEOUT = 10\n", "README.md": "Timeout: 10 seconds\n"}
goal = "Increase the timeout to 30 seconds in settings.py and README.md."
diff = generate_diff(build_environment(files), goal, timeout=60)
print(diff)
if {path for path, _ in parse_diff_per_file(diff)} != files.keys():
    raise ValueError("Expected edits to both files and no other paths")
if input("Apply in memory? [y/N] ").strip().lower() == "y":
    candidate = smartapply(diff, files, timeout=60)
    print(candidate)
```

A repair can send a file or excerpt and the patch to the provider. Review the **resulting text** as well as the proposal before writing anything. The [runnable example](https://github.com/255BITS/patchling-py/blob/main/examples/usage_example.py) uses a real provider when you pass `--live`.

## Review changes from the terminal

Run these commands separately from the project root. Check the selected files before calling a model. The first command places a preview on the clipboard or in `prompt.txt`. The second needs a key and creates a new `diff.patch`. It refuses to overwrite an earlier proposal.

```bash
patchling "Increase the timeout to 30 seconds" settings.py
patchling "Increase the timeout to 30 seconds" settings.py --call
git apply --check diff.patch
```

Read `diff.patch`. To apply exactly what Git checked, use `git apply diff.patch`. If Git rejects it, try [`patchling-apply diff.patch`](https://gptdiff.255labs.xyz/patchling-apply/). It finds edits that moved or whose context changed a little, calls no model and needs no key. If one edit does not fit, it writes nothing and names the file and hunk. Add `--check --smart-match` to test a patch without writing.

**To let a model repair what does not fit, add `--repair`.** It can send file text to your provider and cost money. `--model-first` sends every ordinary edit to a model, even one that fits. That was the default up to version 0.9.10, so with an older version use `patchling-apply --local-only diff.patch` to stay local.

`patchling "goal" --apply` generates a fresh proposal with a model and writes it to disk in one step. It merges the same way and takes the same `--repair` and `--model-first`. It can create new files and edit existing files from your original selection. Version 0.9.6 can also change other existing files. Check the proposed targets separately.

A failing apply exits with status `1`. With a model it can leave successful changes on disk. Inspect `git status --short` and `git diff` before retrying. See [CLI options](https://github.com/255BITS/patchling-py/blob/main/docs/cli.md) and [bounded verification](https://github.com/255BITS/patchling-py/blob/main/docs/examples/automation.md). The legacy commands `gptdiff` and `gptpatch` remain available.

## Recover a saved proposal

Patchling 0.9.9 adds [diagnostics, checkpoints and validation](https://gptdiff.255labs.xyz/recovery/).
Start with a read-only check. The second command writes complete files, keeps
unfinished files private and exits nonzero if any edit is pending. After
reviewing and resolving the conflict, resume from the same project root.

```bash
patchling-apply --check --smart-match --anchored-context --diagnostics ../proposal.patch
patchling-apply --recovery-dir ../run --diagnostics ../proposal.patch
patchling-apply --resume ../run --local-only --diagnostics
```

These commands make zero model requests. Add `--local-only` to the second
command to require a match across the whole proposal before writing any
project file. Keep the new checkpoint directory private and outside Git.

## Use OpenAI directly

`patchling --openai` uses `OPENAI_API_KEY` and OpenAI Chat Completions for every requested step. Set the key in your environment. Check `patchling --help` for the flag before using this example. This flag requires 0.9.9 or newer.

```bash
patchling "Increase the timeout to 30 seconds" settings.py --openai --call \
  --model gpt-6.3-astra --reasoning-effort xhigh
# After reviewing diff.patch, apply it. A different model repairs only what does not fit.
patchling-apply diff.patch --repair --openai --model gpt-6-luna --reasoning-effort none
```

Both commands can incur charges. See the [CLI guide](docs/cli.md#direct-openai) for a single-command example with independent filtering, generation and patch settings. In Python, pass `**openai_options(...)` to the [operation](docs/api.md#openai_options) that should use OpenAI.

Since 0.10.0, Patchling can [read an accepted background proposal again](docs/recovery.md#reconnect-to-an-accepted-proposal) after an interruption, without paying for a second one. In Python, use [`reconnect_openai_diff`](docs/api.md#reconnect_openai_diff).

For scored file selection, add `--openai --filter-relevant --filter-api decisions`. Adjust `--filter-threshold` to trade a smaller prompt for a higher risk of missing a file. The [comparison script](bench/relevance/README.md#compare-openai-file-selection) measures the tradeoff on a labeled corpus.

## Choosing a Model

Patchling uses [Hy4 Flash](https://nano-gpt.com/models/text/tencent/hy4-flash) (`tencent/hy4-flash`) for generation, repair and filtering. It accepts text and images. Its filter requests disable reasoning to keep the yes or no response short. Check [NanoGPT’s catalog](https://nano-gpt.com/models/text) for current rates and other IDs. Set `PATCHLING_MODEL`, `PATCHLING_SMARTAPPLY_MODEL` and `PATCHLING_FILTER_MODEL` to `xiaomi/mimo-v2.6-flash` to keep the previous defaults for all three tasks.

The December 3 JavaScript benchmark below predates this change. It measured 30 small code, JSON, SVG and Markdown edits. Hy4 Flash was not part of that run.

Patchling JS · NanoGPT transformations · 2026-12-03 UTC

| NanoGPT model | Applied and correct | Repair calls | Billed USD | List-price USD¹ | Median time² |
| --- | --- | --- | --- | --- | --- |
| google/gemini-3.1-flash-lite | 30/30 (100.0%) | 0 | $0.00490 | $0.00516 | 1.95 s |
| minimax/minimax-m3.1-flash | 30/30 (100.0%) | 0 | $0.00000 | $0.00648 | 2.21 s |
| openai/gpt-5.4-nano | 30/30 (100.0%) | 0 | $0.00580 | $0.00611 | 3.20 s |
| xiaomi/mimo-v2.6-flash | 30/30 (100.0%) | 0 | $0.00000 | $0.00157 | 2.52 s |
| deepseek/deepseek-v4.1-flash-1017 | 29/30 (96.7%) | 1 | $0.00000 | $0.00166 | 1.76 s |
| z-ai/glm-5.3-flash | 27/30 (90.0%) | 0 | $0.00000 | $0.00599 | 8.29 s |
| qwen/qwen3-coder-next | 25/30 (83.3%) | 2 | $0.00000 | $0.00244 | 2.15 s |
| meta-llama/llama-3.3-70b-instruct | 18/30 (60.0%) | 7 | $0.00000 | $0.00092 | 3.59 s |

¹ Costs cover all 30 tasks and repairs. Billed amounts reflect this account’s coverage. List price uses reported tokens at catalog rates. ² Median elapsed time includes failures.

[Method and rerun instructions](https://github.com/255BITS/patchling/tree/main/benchmark/models) · [Per-task measurements](https://github.com/255BITS/patchling/blob/main/benchmark/models/results/2026-12-03.jsonl)

### Environment variables

| Variable | Used for | Default |
| --- | --- | --- |
| `PATCHLING_LLM_API_KEY` | Model requests | Supply a provider key |
| `PATCHLING_LLM_BASE_URL` | OpenAI-compatible endpoint | `https://nano-gpt.com/api/v1/` |
| `PATCHLING_MODEL` | Library generation and repair, CLI generation | `tencent/hy4-flash` |
| `PATCHLING_FILTER_MODEL` | Relevance checks | `tencent/hy4-flash` |
| `PATCHLING_SMARTAPPLY_MODEL` | CLI repair only, with `--repair` or `--model-first` | `tencent/hy4-flash`, independent of `PATCHLING_MODEL` |
| `PATCHLING_SMARTAPPLY_API_KEY` / `PATCHLING_SMARTAPPLY_BASE_URL` | CLI repair credentials and endpoint | Corresponding `PATCHLING_LLM_*` settings |

For the library, pass `model=`, `api_key=` or `base_url=` to override settings per call. CLI generation accepts `--model`. CLI repair accepts `patchling --applymodel` or `patchling-apply --model`. Legacy `GPTDIFF_` names still work when the corresponding `PATCHLING_` name is absent.

## Other runtimes and integrations

- [JavaScript](https://github.com/255BITS/patchling) for browser and Node, and [Rust](https://github.com/255BITS/patchling/tree/main/rust) for the native in-memory subset, available from source.
- [Build a game that improves with each run](https://gptdiff.255labs.xyz/examples/saltmere/). Follow the diagram, [try two short scripts](https://github.com/255BITS/patchling-saltmere/tree/main/mini) and branch one game into two endings without a key. [Play The Bells of Saltmere](https://255bits.github.io/patchling-saltmere/play/) or [apply its fireball patch](https://255bits.github.io/patchling-saltmere/#patch).
- [Browser demos](https://255bits.github.io/patchling-examples/gallery.html), [patchling.app](https://patchling.app) and [Nanoodle](https://nanoodle.com).
- [Python notebook in Colab](https://colab.research.google.com/github/255BITS/patchling-examples/blob/master/notebooks/catalog.ipynb) for editing a three-file catalog and filtering a larger tree. It runs without a key after installation. Set `LIVE = True` to use NanoGPT.
- [Framework examples](https://github.com/255BITS/patchling-py/blob/main/examples/integrations/README.md) for OpenAI Agents SDK, Claude Agent SDK and LangChain. [MCP server](https://github.com/255BITS/patchling-py/blob/main/mcp-server/README.md) for editor integrations.

## Getting help

[Report bugs on GitHub](https://github.com/255BITS/patchling-py/issues) with a minimal example.

Want your Python agent to wait for approval before writing the results of `smartapply` to disk? [Contact 255labs for paid integration support](https://255labs.xyz/consulting/ai/ai-agents.html?project=patchling-py#contact).

## Testing and documentation

```bash
python -m pip install -e '.[test,docs]' -e ./mcp-server
python -m pytest -q tests/ mcp-server/tests/
mkdocs build --strict
```

The tests use mocked transports and loopback servers. [Testing notes](https://github.com/255BITS/patchling-py/blob/main/docs/development/testing.md) cover optional live checks, [AI Agent Toolbox](https://github.com/255BITS/ai-agent-toolbox) compatibility and the documentation examples. Run `mkdocs serve` to preview the guide.

MIT licensed. Built by [255labs](https://255labs.xyz).

## Publishing to PyPI

Register the GitHub Trusted Publisher for `255BITS/patchling-py`, workflow
`publish.yml`, environment `pypi`, in the
[project's PyPI publishing settings](https://pypi.org/manage/project/patchling/settings/publishing/).
The GitHub environment permits deployments from `main`.

After the version and changelog land, submit a release PR updating
`.github/pypi-release.txt` with the version and the full commit SHA to ship.
PR checks build the wheel and sdist from that commit and run the offline suite.
Once the release PR is merged and publication is approved, run:

```sh
read -r version revision < .github/pypi-release.txt
gh workflow run publish.yml --repo 255BITS/patchling-py --ref main -f version="$version"
```

The workflow uploads missing
versions through Trusted Publishing, verifies both file hashes, installs the
public package in clean environments on Python 3.10–3.13, and creates a GitHub
release at the pinned commit after a successful upload. If a post-upload job
fails, rerun failed jobs on the original workflow run.
