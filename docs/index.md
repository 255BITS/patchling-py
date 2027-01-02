# Patchling for Python

Turn an editing request into a unified diff or bring a patch of your own. Inspect the changes in memory and choose what to write.

[Quickstart →](quickstart.md){ .md-button .md-button--primary }
[API reference](api.md){ .md-button }
[CLI reference](cli.md){ .md-button }

**[Build a game that improves with each run](examples/saltmere.md)** · Watch a fireball change, follow the diagram and try two short scripts without a key. [Play the finished RPG](https://255bits.github.io/patchling-saltmere/play/).

## Try a local edit

Install the package with Python 3.10 or newer. See [installation](installation.md) for virtual environments and provider settings.

```bash
python -m pip install patchling
```

Now change the timeout in a copy of `settings.py`. This patch matches exactly, so you can run this example offline without an API key.

```python
from patchling import smartapply

files = {"settings.py": "TIMEOUT = 10\n"}
diff = """--- a/settings.py
+++ b/settings.py
@@ -1 +1 @@
-TIMEOUT = 10
+TIMEOUT = 30
"""
candidate = smartapply(diff, files, api_key="")
print(candidate["settings.py"])  # TIMEOUT = 30
assert files["settings.py"] == "TIMEOUT = 10\n"
```

You should see `TIMEOUT = 30`. The original dictionary still holds `TIMEOUT = 10`.

**When does a model get involved?** The empty key keeps this example local in Patchling 0.9.7 and later. With a configured key, `smartapply` can send difficult hunks and file content for repair. The [quickstart](quickstart.md) walks through generation and review.

## Where to start

| I want to… | Guide |
| --- | --- |
| Generate a reviewable patch from a goal | [Quickstart](quickstart.md) |
| Choose a model or an endpoint | [Configuration](installation.md#configuration) |
| Edit, create or delete files in memory | [Basic examples](examples/basic.md) |
| Handle partial failures and asynchronous requests | [Python API](api.md) |
| Work on a project directory | [CLI reference](cli.md) and [applying a diff](patchling-apply.md) |
| Let a coding agent apply patches | [Use with coding agents](agents.md) |
| Limit context and inspect costs | [Filtering and token budgets](examples/advanced.md) |
| Check results before another attempt | [Bounded automation](examples/automation.md) |

## Other runtimes

[JavaScript](https://github.com/255BITS/patchling) supports browser and Node applications. The [Rust crate](https://github.com/255BITS/patchling/tree/main/rust) provides a native in-memory subset from source. Try the [browser examples](https://255bits.github.io/patchling-examples/gallery.html) or explore the [Python examples](https://github.com/255BITS/patchling-py/tree/main/examples).

These pages cover Patchling 0.10.2. Check your installed version with `patchling --version` and consult the [changelog](https://github.com/255BITS/patchling-py/blob/main/CHANGELOG.md) for changes between versions.
