# Patchling for Python

Generate a unified diff from a goal, review it, and apply it to a dictionary of text files. If you already have a patch, start with `smartapply`. It tries local matching first and can ask a model to resolve a difficult hunk.

[Quickstart](https://github.com/255BITS/patchling-py/blob/main/docs/quickstart.md) · [Python API](https://github.com/255BITS/patchling-py/blob/main/docs/api.md) · [CLI](https://github.com/255BITS/patchling-py/blob/main/docs/cli.md) · [Coding agents](https://gptdiff.255labs.xyz/agents/) · [Examples](https://github.com/255BITS/patchling-py/tree/main/examples/) · [Documentation site](https://gptdiff.255labs.xyz/)

## Try a patch without a key

On Python 3.10 or newer, run `python -m pip install --upgrade patchling`. This guide covers 0.9.10. Check your installation with `patchling --version`.

This exact edit runs locally. The original dictionary stays available for comparison.

```python
from patchling import smartapply

files = {"settings.py": "TIMEOUT = 10\n"}
diff = """--- a/settings.py
+++ b/settings.py
@@ -1 +1 @@
-TIMEOUT = 10
+TIMEOUT = 30
"""
updated = smartapply(diff, files)
assert updated["settings.py"] == "TIMEOUT = 30\n"
assert files["settings.py"] == "TIMEOUT = 10\n"
```

From the checkout, run `python examples/usage_example.py` to see a two-file edit with a recorded model response. It exercises diff extraction, path checks and application, then verifies both results without network access.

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
