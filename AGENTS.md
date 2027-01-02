# Working on patchling-py

This is the Python package `patchling`: a library and CLI that generate diffs with a model and apply them. The JavaScript and Rust implementations are in [255BITS/patchling](https://github.com/255BITS/patchling). To use Patchling on another project, read `docs/agents.md`.

## Which function

- `apply_anchored(diff, files)` and `plan_anchored(diff, files)` are the portable API. They work in memory, never call a model and give the same map or the same error code in all three languages. The rules are in the [executor contract](https://github.com/255BITS/patchling/blob/main/docs/executor-contract.md).
- `apply_partial(diff, files)` applies each hunk that fits and reports on every one, also offline. JavaScript has the same function. Rust does not.
- `apply_diff(project_dir, diff)` **writes to disk** and returns a `bool`. JavaScript and Rust functions with that name work in memory.
- `smartapply(diff, files)` works in memory. It can send files to a paid model when no local match is found, unless `local_only=True`.

The [API reference](docs/api.md#swap-runtimes) has the full comparison and the error codes.

## Map

| Path | Contents |
| --- | --- |
| `patchling/applydiff.py` | Parse unified diffs, check paths, match hunks, write to disk |
| `patchling/_hunks.py` | Conservative matcher behind `apply_anchored` and `plan_anchored` |
| `patchling/_partial.py` | `apply_partial`, built on both matchers |
| `patchling/_errors.py` | `PatchError` and its codes |
| `patchling/editblocks.py` | SEARCH/REPLACE blocks and labelled whole files |
| `patchling/core.py` | Generation, `smartapply` and the `patchling` command |
| `patchling/repair_window.py` | Source excerpts sent to a repair model |
| `patchling/gptpatch.py` | The `patchling-apply` command |
| `patchling/_application.py`, `patchling/_recovery.py` | v2 receipts, checkpoints and resume |
| `patchling/_background.py`, `patchling/_jobs.py` | OpenAI background proposals, and reading one again with GET requests only |
| `patchling/relevance.py` | Relevance filter and its cache, described in `CACHE_PROTOCOL.md` |
| `patchling/integrations/` | Tools for OpenAI Agents, Claude Agent SDK and LangChain |
| `mcp-server/` | A separate package, `patchling-mcp` |
| `shim/` | The old `gptdiff` package name |
| `skills/apply-patch/SKILL.md` | A skill for users' coding agents |

`docs/concepts/architecture.md` covers the rest.

## Commands

Run these from the root of this checkout, in a virtual environment.

```sh
python -m pip install -e '.[test,docs]' -e ./mcp-server
python -m pytest -q tests/ mcp-server/tests/
mkdocs build --strict
```

The full suite takes a few minutes. For a change to matching, start with `python -m pytest -q tests/test_executor_contract.py tests/test_executor_rules.py`.

With the JavaScript repository checked out next to this one, and Node and Rust installed, compare all three implementations:

```sh
python ../patchling/benchmark/differential.py --cases 200
```

## Rules

- Refuse rather than guess. A wrong file reported as success is the worst outcome.
- Never mutate an input map. Leave every file alone when a local patch is refused.
- Change matching behaviour in JavaScript, Python and Rust together. Add a case to `tests/fixtures/executor-contract.json`. It must stay identical to `test/fixtures/executor-contract.json` in the JavaScript repository. So must `tests/fixtures/partial-patches.json`, `tests/fixtures/repair-checks.json`, `CACHE_PROTOCOL.md` and the files in `tests/fixtures/parity/`.
- Never set `LIVE_LLM`. It turns on tests that make paid requests. Do not run examples with `--live` either.
- Do not run Python from a directory that contains a `patchling` checkout. `import patchling` can then load that folder as an empty package, and you get `cannot import name ... (unknown location)`. Run from the root of this checkout.
- Python snippets in `README.md` and most pages in `docs/` run as tests. See `tests/test_docs_examples.py`.
- Do not publish, tag or bump the version unless asked. Releases go only through `.github/workflows/publish.yml`, which builds the commit pinned in `.github/pypi-release.txt`. See "Publishing to PyPI" in `README.md`.
- Note user-visible changes under "Unreleased" in `CHANGELOG.md`.
