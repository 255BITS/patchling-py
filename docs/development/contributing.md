# Contributing to Patchling

## Set up the checkout

Use Python 3.10 or later. The following commands assume a POSIX shell.

```bash
git clone https://github.com/255BITS/patchling-py.git
cd patchling-py
python -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[test,docs]' -e ./mcp-server
python -m pytest -q tests/ mcp-server/tests/
mkdocs build --strict
```

Use `mkdocs serve` for a local preview. The [testing guide](testing.md) lists focused checks.

## Prepare a change

1. Reproduce the behavior with a small, offline fixture.
2. Check the affected public API, CLI flags and compatibility aliases. For shared behavior, compare the [JavaScript package](https://github.com/255BITS/patchling) and [Rust subset](https://github.com/255BITS/patchling/tree/main/rust).
3. Add a regression test with the expected output and failure handling. Use recorded responses or a local transport for model behavior.
4. Update the [API reference](../api.md), [CLI reference](../cli.md) and examples where relevant.
5. Describe the user-visible effect, tests run and any limits in the pull request.

Coding agents should start with [`AGENTS.md`](https://github.com/255BITS/patchling-py/blob/main/AGENTS.md). See the [implementation map](../concepts/architecture.md) for the modules responsible for generation, matching and verification.
