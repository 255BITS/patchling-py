# Filtering and token budgets

A large project can exceed a provider’s context limit. Start by supplying only paths the task needs. If you need a model to select them, measure the extra requests too.

## Inspect selections offline

This example injects a deterministic answer in place of a provider. It still exercises the filter, ordered decisions, default exclusions and environment budget. The placeholder key is only for the injected transport.

```python
from patchling import build_environment, filter_relevant

files = {
    "settings.py": "TIMEOUT = 10\n",
    "README.md": "Set the timeout in settings.py\n",
    "theme.css": "body { color: blue; }\n",
    "package-lock.json": "{}",
}

def recorded_answer(**request):
    prompt = request["messages"][-1]["content"]
    answer = "yes" if "timeout" in prompt.lower() else "no"
    return {"choices": [{"message": {"content": answer}}]}

selected = filter_relevant(
    files, "Change the request duration", api_key="offline",
    call_llm=recorded_answer, cache=False, concurrency=2,
)
assert list(selected.files) == ["settings.py", "README.md"]
assert not selected.failed_open
for decision in selected.decisions:
    print(decision.path, decision.decision, decision.skipped_reason)
environment = build_environment(selected.files, token_budget=2_000, on_over_budget="error")
assert "File: theme.css" not in environment
```

To use the provider, configure [a real key](../installation.md#configuration) and remove both `api_key="offline"` and `call_llm=recorded_answer`. The filter sends eligible contents or previews to the provider. A malformed or failed decision includes that file. Check `selected.failed_open` and the final token estimate before asking for a diff.

## Keep the full snapshot

Send `environment` to `generate_diff`. After review, pass the original `files` to `smartapply` to preserve paths such as `theme.css` that were left out of the generation prompt. A filtered prompt cannot prevent the model from targeting another path. Check `parse_diff_per_file` if edits must stay within a defined set.

## Measure the whole request

- `build_environment` estimates the serialized input. The goal, system messages, images and response require additional context.
- The [relevance filter](../api.md#filter_relevant) truncates previews to its own input limits. If it selects a file, generation receives the original text.
- `generate_diff(..., on_usage=callback)` reports usage for generation. Filter and repair calls have separate costs.
- A disk cache can reuse matching decisions. Keep cache and decision files outside the directory you scan.

For a larger runnable example, open the [catalog notebook](https://colab.research.google.com/github/255BITS/patchling-examples/blob/master/notebooks/catalog.ipynb). After installation it runs locally on 200 sample files without a key. Set `LIVE = True` for NanoGPT.
