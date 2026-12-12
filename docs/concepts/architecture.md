# Implementation map

The public Python entry points are exported from [`patchling/__init__.py`](https://github.com/255BITS/patchling-py/blob/main/patchling/__init__.py). A host can use generation, application or both.

| Stage | Module | Responsibility |
| --- | --- | --- |
| Configuration | `env.py` | Process settings, in-process overrides and defaults |
| Input | `core.py` | Directory scan, environment serialization, images and token budgets |
| Optional filtering | `relevance.py` | Per-file decisions, retries, cache and concurrency |
| Generation | `core.py`, `prompts.py`, `_completion.py` | Request construction, response checks, streaming and usage |
| Parsing | `applydiff.py`, `editblocks.py` | Diff fences, path grouping, unified hunks and SEARCH/REPLACE |
| Application | `core.py`, `applydiff.py`, `repair_window.py` | Local matching, model repair and validation |
| Verification | `transforms.py` | Round limit, feedback to the next proposal and result log |
| CLI | `core.py`, `gptpatch.py` | Prompt preview, review file, disk writes and status reporting |

## What runs concurrently

The relevance filter bounds concurrent checks and returns decisions in input order. The in-memory applier can work on different files concurrently. It keeps sections for the same path ordered. For asynchronous applications, `agenerate_diff`, `asmartapply` and `afilter_relevant` await model I/O. `transform` uses synchronous verification.

## Boundaries between runtimes

The Python and JavaScript packages compare deterministic patch results and intercepted fallback calls using the [differential corpus](https://github.com/255BITS/patchling/tree/main/benchmark). The relevance filters share a [disk cache protocol](https://github.com/255BITS/patchling-py/blob/main/CACHE_PROTOCOL.md). The [native Rust subset](https://github.com/255BITS/patchling/tree/main/rust) documents its own supported formats and restrictions.

The Python `apply_diff` function takes a project directory and writes files. For an in-memory Python counterpart to the JavaScript file-map workflow, use `smartapply` or `smartapply_detailed`. See [core concepts](../concepts.md).
