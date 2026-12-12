# Testing Patchling

From a [development checkout](contributing.md), install the test extras and run the Python and MCP suites together.

```bash
python -m pip install -e '.[test]' -e ./mcp-server
python -m pytest -q tests/ mcp-server/tests/
```

Both installs are editable. If a test still exercises an earlier server version, run the install command again in the environment used by pytest. Restart any running MCP server to load code changes.

Tests use local fixtures, stub providers and loopback HTTP servers. The loopback tests need permission to bind local sockets. Leave `LIVE_LLM` unset to avoid paid inference. When explicitly enabled with `LIVE_LLM=1`, the relevance live test uses the configured endpoint and key.

## Focused checks

```bash
python -m pytest -q tests/test_cli_review.py tests/test_cli_apply_outcomes.py tests/test_cli_transitions.py
python -m pytest -q tests/test_docs_examples.py tests/test_framework_tools.py
python -m pytest -q tests/test_relevance.py tests/test_async_api.py
python examples/usage_example.py
```

Run the docs suite after changing a Python snippet. It exercises local edits, model response extraction and validation, including the examples that use async I/O. Run `mkdocs build --strict` with the docs extra installed to check internal links and navigation.

## Regressions across runtimes

A useful patch regression includes the initial contents, exact patch, expected final map or failure, and a check that the input remained unchanged. Include line endings and the final newline. For a multi-file failure, test both `smartapply` and `smartapply_detailed`. Disk tests belong under pytest’s `tmp_path` fixture.

The JavaScript and Python repositories compare deterministic results and intercepted repair calls. Their [shared relevance fixture](https://github.com/255BITS/patchling-py/blob/main/tests/fixtures/parity/relevance.json) covers model options, malformed responses, token estimates and cache keys. Update both copies together when changing the contract.

## Dependency compatibility

For a pinned [AI Agent Toolbox](https://github.com/255BITS/ai-agent-toolbox) check, use a separate environment.

```bash
python -m pip install -e '.[test]' 'ai-agent-toolbox==1.0.3'
python -m pip check
TOOLBOX_VERSION=1.0.3 python -m pytest -q tests/
```
