# Bounded automation

Give each run a specific goal, a check and a stopping point. `transform` takes a snapshot and produces a candidate in memory. A failed check can guide another attempt. A passing check establishes only what that check measured.

For a complete game project, [follow the Saltmere build loop](saltmere.md). It feeds simulation and browser results into the next proposal and keeps the last passing game available.

## Try two rounds without a key

The recorded first reply changes the port to the wrong value. The verifier detects that mistake. The second patch starts from the first candidate and fixes it. No command is executed and no project files are written.

```python
import json
from patchling import transform

original = {"config.json": '{"port": 80}\n'}
attempts = iter([(80, 8000), (8000, 8080)])

def recorded_response(**request):
    before, after = next(attempts)
    patch = (
        "```diff\n--- a/config.json\n+++ b/config.json\n@@ -1 +1 @@\n"
        f'-{{"port": {before}}}\n+{{"port": {after}}}\n```'
    )
    return {"choices": [{"message": {"content": patch}}]}

def verify(files):
    if files.keys() != original.keys() or json.loads(files["config.json"]) != {"port": 8080}:
        return "Keep only config.json and set port to the integer 8080."
    return True

result = transform(
    original, "Set the port to 8080", verify=verify, max_rounds=2,
    generate={"call_llm": recorded_response},
)
assert result.verified and len(result.log) == 2
assert result.log[0].error and result.log[1].error is None
assert original["config.json"] == '{"port": 80}\n'
print(result.files["config.json"])
```

With a configured provider, omit `generate={"call_llm": recorded_response}` to request real proposals. A round can involve multiple provider calls. The round count limits attempts, not total spending. Verifier diagnostics may go into the next prompt, so keep secrets out of error messages.

If the limit is reached, `result.verified` is false and `result.files` contains the last applied candidate. Keep the original and inspect `result.log`. See the [API contract](../api.md#transform) for exceptions and retry behavior.

## Check a project

From the source checkout, [`examples/01.fix.py`](https://github.com/255BITS/patchling-py/blob/main/examples/01.fix.py) runs one check and preserves its exit status. Without `--live` it makes no model call. The command you choose still runs in your working directory.

```bash
python examples/01.fix.py -- python -m pytest -q tests/test_cli_review.py
```

Add `--live --file path/to/source.py` before `--` to send selected files and the last 4,000 characters of the output if the check fails. Review the output for sensitive information before enabling this. The script prints the proposed diff on standard output and the check log on standard error. It leaves the proposed edits unapplied.

If generation fails or proposes a file outside your selection, the script prints a diagnostic on standard error. Standard output stays empty. The exit status still belongs to the check.

### Review and test a proposed fix

From the source checkout, run the [fix-test agent](https://github.com/255BITS/patchling-py/blob/main/agents/fix-test-agent.py) without arguments for a local pytest run.

```bash
python agents/fix-test-agent.py
```

Add `--live` to request a proposed fix if pytest fails. This can send tracked Python files under `patchling/` and `tests/` plus the last 4,000 characters of the test log. Generation and repair can incur charges. Use a disposable checkout and review the actual candidate, including any edits to tests, before approving code that pytest will execute.

- Answer **y** to write the displayed patch and run pytest. Another model request follows only if the new check fails, up to three rounds in total.
- Press Enter or answer **n** to stop before writing this candidate. An unrecognized patch, a changed target or a provider error also stops the run.
- Approved edits stay in the checkout if a later check fails or you stop. Inspect `git status --short` and `git diff` before retrying.
