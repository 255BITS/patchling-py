# Patchling for Python

Turn an editing request into a unified diff. Inspect the proposal, apply it in memory, then decide whether to write any files. You can also start with a diff from another tool.

## Try a local edit

After [installation](installation.md), run this example in Python. The hunk matches exactly, so it needs no API key or network connection.

```python
from patchling import smartapply

files = {"settings.py": "TIMEOUT = 10\n"}
diff = """--- a/settings.py
+++ b/settings.py
@@ -1 +1 @@
-TIMEOUT = 10
+TIMEOUT = 30
"""
candidate = smartapply(diff, files)
print(candidate["settings.py"])  # TIMEOUT = 30
assert files["settings.py"] == "TIMEOUT = 10\n"
```

For a difficult hunk, `smartapply` may send file content and the patch to a model. Review the actual result before saving. The [quickstart](quickstart.md) covers generation, review and local verification.

## Where to start

| I want to… | Guide |
| --- | --- |
| Generate a reviewable patch from a goal | [Quickstart](quickstart.md) |
| Choose a model or an endpoint | [Configuration](installation.md#configuration) |
| Edit, create or delete files in memory | [Basic examples](examples/basic.md) |
| Handle partial failures and asynchronous requests | [Python API](api.md) |
| Work on a project directory | [CLI reference](cli.md) and [applying a diff](patchling-apply.md) |
| Limit context and inspect costs | [Filtering and token budgets](examples/advanced.md) |
| Check results before another attempt | [Bounded automation](examples/automation.md) |

## Other runtimes

[JavaScript](https://github.com/255BITS/patchling) supports browser and Node applications. The [Rust crate](https://github.com/255BITS/patchling/tree/main/rust) provides a native in-memory subset from source. Try the [browser examples](https://255bits.github.io/patchling-examples/) or explore the [Python examples](https://github.com/255BITS/patchling-py/tree/main/examples).

These pages describe the [source tree](https://github.com/255BITS/patchling-py). Check your installed version with `patchling --version` and consult the [changelog](https://github.com/255BITS/patchling-py/blob/main/CHANGELOG.md) for differences from the published package.
