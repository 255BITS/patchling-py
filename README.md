# Patchling

> _Formerly **gptdiff**. Same library, same API — `pip install patchling` (the `gptdiff` package still resolves during the transition)._

**Natural-language code transformation, as a library.** Hand Patchling a dict of files and a plain-English goal; get back a unified diff — and, via `smartapply`, the transformed files. It's a bounded primitive you embed inside your own software systems, not an open-ended coding agent.

```python
from patchling import generate_diff, smartapply, build_environment

files = {"main.py": "def old_name():\n    print('Need renaming')\n"}

diff = generate_diff(build_environment(files), "Rename old_name to new_name")
updated = smartapply(diff, files)

print(updated["main.py"])
```

Files in, files out. No filesystem access required, no agent harness. The hard part — applying an LLM-generated diff that `git apply` would reject — is what `smartapply` solves: per-file, AI-assisted patch resolution that survives fuzzy hunks, renames, new files, and deletions.

🌐 Project home: [patchling.app](https://patchling.app) — try it live in your browser · 📚 Full documentation at [gptdiff.255labs.xyz](https://gptdiff.255labs.xyz/)

[![Open in Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/255BITS/patchling-examples/blob/master/notebooks/catalog.ipynb)

Try the Python API with a NanoGPT key. The notebook edits a three-file book catalog in memory and runs the relevance filter over 200 files.

Prefer the browser? The same primitive ships on npm as **[patchling for JS](https://github.com/255BITS/patchling)**
(`generateDiff` + `smartapply`, zero-dependency ESM) — try the **[live demos →](https://255bits.github.io/patchling-examples/)**.

---

## The Patchling family

The same primitive exists for every runtime, and it powers a real product:

| Project | What it is |
|---------|------------|
| **patchling for Python** (this repo) | Python library + CLI tools — [PyPI](https://pypi.org/project/patchling/) |
| **[patchling for JS](https://github.com/255BITS/patchling)** | Zero-dependency ESM package for browser and Node — `generateDiff` + `smartapply` on in-memory file maps — [npm](https://www.npmjs.com/package/patchling) |
| **[patchling.app](https://patchling.app)** | Project homepage with a live in-browser demo of the whole diff → smartapply loop |
| **[nanoodle.com](https://nanoodle.com)** | Visual AI workflow editor built on patchling — no server, no signup, bring your own key. See the primitive working in production |
| **[Live demos](https://255bits.github.io/patchling-examples/)** | Browser examples: LLM-edited games, 3D scenes, stream overlays, AI characters |

Building for the browser? Start with [patchling for JS](https://github.com/255BITS/patchling). Building a Python backend, pipeline, or your own agent? You're in the right repo.

---

## MCP server

Use Patchling from Claude Code, Cursor, or Codex over stdio. The [MCP server README](mcp-server/README.md) covers installation, workspace scoping, and all three tools.

## Quick Start

### 1. Install

```bash
pip install patchling
```

Verify the installed CLI version with `patchling --version` or `patchling-apply --version`.

### 2. Set your API key

Works with any OpenAI-compatible endpoint. Get a key at [nano-gpt.com/api](https://nano-gpt.com/api), or point `PATCHLING_LLM_BASE_URL` at your own provider.

```bash
# Linux/macOS
export PATCHLING_LLM_API_KEY='your-api-key'

# Windows
set PATCHLING_LLM_API_KEY=your-api-key
```

### 3. Transform files in your code

```python
from patchling import generate_diff, smartapply, build_environment

files = {
    "models.py": "class User:\n    name = CharField()",
    "tests/test_models.py": "def test_user():\n    User(name='Test').save()",
}

diff = generate_diff(
    build_environment(files),
    "Rename the 'name' field to 'username' across all layers",
)
files = smartapply(diff, files)
```

The diff is plain unified-diff text — log it, review it, gate it behind approval, or apply it immediately. That's the point: your system stays in control of what changes and when.

See [examples/usage_example.py](examples/usage_example.py) for a runnable version.

---

Use Patchling as an agent tool with the **OpenAI Agents SDK**, **Claude Agent SDK**, or **LangChain**. Each adapter can propose an edit from a goal or apply a supplied diff to an in-memory snapshot. [Setup and runnable offline examples](examples/integrations/README.md)

## Core API

- `generate_diff(environment: str, goal: str, model: str = ...) -> str` — generates a unified diff implementing the goal. `model` defaults to the `PATCHLING_MODEL` env var.
- `smartapply(diff_text: str, files: dict[str, str], model: str = ...) -> dict[str, str]` — applies a diff with AI-powered conflict resolution. Handles new files, deletions, and hunks that standard patching rejects. Returns a new dict; input is not mutated.
- `build_environment(files: dict[str, str]) -> str` — serializes a files dict into the environment string `generate_diff` expects. Pass `filter_relevant=True` and `task=` to drop files a cheap model marks irrelevant first. Use `on_token_estimate` to receive the estimated size. The builder warns above `token_budget` (default 128,000 tokens), or raises with `on_over_budget="error"`.
- `filter_relevant(files, task, model=..., concurrency=..., cache=...) -> FilterRelevantResult` — opt-in relevance filter for large directories. Each file is sent, with the task, to a cheap OpenAI-compatible model that answers yes/no. Only the `yes` files are returned for `generate_diff` and `smartapply`. The default model is `xiaomi/mimo-v2.6-flash`. The JS counterpart is `filterRelevant`. On one Flask CLI task (2026-12-03, Flask `182ce3d`), prompt version 3 at patchling-py `7d8231a` kept 19 of 224 files, including all 3 edit targets (100% recall and 15.8% precision). The filter used 341,519 tokens, 1.031× the 331,234-token full-tree prompt. [Labels, decisions, and method](bench/relevance/#flask-routes-fixture).
- `load_project_files(path, cwd) -> dict` / `save_files(files, base_dir)` — optional filesystem helpers for when you *do* want to read/write a real project (respects `.gitignore` and `.gptignore`).

Full signatures, error handling, and edge cases: [API Reference](https://gptdiff.255labs.xyz/api/).

**Aider edit blocks.** Pass a relative path on its own line, followed by a fenced SEARCH/REPLACE block or the complete file in a code fence. Wrap paths containing spaces in backticks.

    src/config.py
    ```python
    <<<<<<< SEARCH
    timeout = 10
    =======
    timeout = 30
    >>>>>>> REPLACE
    ```

Blocks for a file run in order. SEARCH matches whole lines exactly first, then allows a uniform indentation shift and trailing spaces or tabs. A missing or ambiguous match raises `SmartApplyError`. An empty SEARCH creates a missing or empty file. A whole-file block replaces the named file with the exact text between its fences, including its final line ending.

**Pipeline example** — sequential transformations over an in-memory codebase:

```python
from patchling import generate_diff, smartapply, build_environment

files = load_your_codebase()  # dict of {path: content}

for task in [
    "Add python type annotations",
    "Convert string formatting to f-strings",
    "Update deprecated API calls",
]:
    files = smartapply(generate_diff(build_environment(files), task), files)
```

This is the pattern [nanoodle.com](https://nanoodle.com) runs in the browser (via [patchling](https://github.com/255BITS/patchling)): each workflow node is a bounded diff→apply step over an in-memory file map, and the app never touches a server.

---

## Choosing a Model

The following run used the JavaScript implementation of Patchling. Each model received the same 30 small code, JSON, SVG and Markdown edits. A pass required the complete file map to match the expected result after generation and any repair.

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

Use `--model` to select a compatible generation model in the Python CLI.

```bash
export PATCHLING_MODEL='deepseek/deepseek-v4.1-flash-1017'
export PATCHLING_SMARTAPPLY_MODEL='openai/gpt-5-mini'
```

### Environment variables

| Variable | Purpose | Default |
|----------|---------|---------|
| `PATCHLING_LLM_API_KEY` | API key (required) | — |
| `PATCHLING_MODEL` | Model for diff generation | `deepseek/deepseek-v4.1-flash-1017` (`DEFAULT_MODEL`) |
| `PATCHLING_SMARTAPPLY_MODEL` | CLI apply model: `patchling --applymodel` or `patchling-apply --model` overrides it | `openai/gpt-4.1-mini`. Never falls back to `PATCHLING_MODEL` |
| `PATCHLING_LLM_BASE_URL` | OpenAI-compatible endpoint | `https://nano-gpt.com/api/v1/` |
| `PATCHLING_FILTER_MODEL` | Cheap model for `filter_relevant` | `xiaomi/mimo-v2.6-flash` |

> Legacy `GPTDIFF_` spellings of these variables (from the project's gptdiff
> days) still work as aliases: each is consulted when its `PATCHLING_` name is
> unset, and `PATCHLING_` wins when both are set.

---

## Command-Line Tools

The library also ships two CLIs for working on a real project directory.

> The former command names **`gptdiff`** and **`gptpatch`** still work as aliases for `patchling` and `patchling-apply`, so existing scripts don't break.

### patchling

Describe a change; Patchling scans the project (respecting `.gitignore`/`.gptignore`), generates a diff, and optionally applies it:

| Command | What it does |
|---------|--------------|
| `patchling "prompt"` | Writes `prompt.txt` only — preview what would be sent |
| `patchling "prompt" --call` | Generates the diff into `diff.patch` for review |
| `patchling "prompt" --apply` | Generates and applies in one step |

```bash
cd your-project
patchling "Add type hints to all functions" --apply

# Target specific paths
patchling "Add logging" src/api/ src/utils/helpers.py
```

Useful flags: `--model`, `--temperature`, `--prepend <text_or_file_or_url>` (custom instructions), `--image <path>` (visual context), `--filter-relevant` (ask a cheap model which files to send; `--filter-model` picks that model), `--nobeep`. Full list: [CLI Reference](https://gptdiff.255labs.xyz/cli/).

Because changes arrive as diffs, the CLI is git-native: review with `git diff`, keep with `git add -p`, discard with `git checkout .`.

### patchling-apply

Applies an existing unified diff to a project — standard patch logic first, `smartapply` fallback when that fails:

```bash
patchling-apply path/to/diff.patch
patchling-apply --diff "<diff text>"
```

Options: `--project-dir`, `--model`, `--max_tokens`, `--nobeep`. Details: [patchling-apply docs](https://gptdiff.255labs.xyz/patchling-apply/).

Both CLI apply commands exit `1` on a failed file, unsafe path, or empty/invalid
diff, and `0` when all files succeed. Successful per-file changes may remain
after a partial failure; inspect the reported paths before retrying. The
in-memory library `smartapply` API is unchanged.

### Agent loops

Because each invocation is bounded (one goal → one diff), the CLI composes into loops:

```bash
while true; do
  patchling "Add missing test cases for edge conditions" --apply || exit 1
  git add -A && git commit -m "Auto-improvement $(date +%H:%M)" 2>/dev/null
  sleep 30
done
```

One overnight test-coverage loop took a project from 18 to 127 test cases. Recipes and guardrails: [Automation Guide](https://gptdiff.255labs.xyz/examples/automation/).

---

Disk relevance caches retain their v1 JSON format. Concurrent writers coordinate
through a sidecar lock directory; upgrade all writers sharing a cache together.
See [cache coordination and recovery](https://github.com/255BITS/patchling-py/blob/main/CACHE_PROTOCOL.md) for filesystem and failure
semantics.

Coordination requires every writer to use the new protocol. Published npm
`patchling 0.3.1` and Python `patchling <=0.9.4` ignore these claims and can
overwrite newer entries. While any older writer remains active, give upgraded
Python a separate file, such as `.patchling-cache-python.json`, or disable disk
caching. Stop all processes using the old file before copying it to the new path.
Merging the JS fix does not upgrade installed npm clients.

## Testing

```bash
pip install -e .[test]
pytest tests/
```

The compatibility tests use the installed `ai-agent-toolbox` package. Diff
fences use Patchling's shared extractor; XML parsing and tool dispatch use
real Toolbox classes. Only LLM transport and token counting are mocked.
To reproduce a pinned dependency check (also tested with 0.2.0 and 1.0.0):

```bash
python -m pip install -e '.[test]' 'ai-agent-toolbox==1.0.3'
python -m pip check
TOOLBOX_VERSION=1.0.3 pytest tests/
```

## Documentation

Docs live at [gptdiff.255labs.xyz](https://gptdiff.255labs.xyz/). To preview locally:

```bash
pip install .[docs]
mkdocs serve
```

## Related projects

- [patchling.app](https://patchling.app) — project home, with a live in-browser demo
- [patchling for JS](https://github.com/255BITS/patchling) — the browser/Node package on [npm](https://www.npmjs.com/package/patchling)
- [nanoodle.com](https://nanoodle.com) — visual AI workflow editor built on patchling
- [patchling live demos](https://255bits.github.io/patchling-examples/)
- [AI Agent Toolbox](https://github.com/255BITS/ai-agent-toolbox) — powers Patchling's tool-call parsing across models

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
gh workflow run publish.yml --repo 255BITS/patchling-py --ref main -f version=0.9.5
```

Supply the version recorded in the release pin. The workflow uploads missing
versions through Trusted Publishing, verifies both file hashes, installs the
public package in clean environments on Python 3.10–3.13, and creates a GitHub
release at the pinned commit after a successful upload. If a post-upload job
fails, rerun failed jobs on the original workflow run.
