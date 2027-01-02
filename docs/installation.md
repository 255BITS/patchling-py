# Installation

Patchling requires Python 3.10 or later. Use a virtual environment to keep project dependencies separate.

## Install via pip

```bash
python -m pip install --upgrade patchling
patchling --version
patchling-apply --version
```

The [PyPI release history](https://pypi.org/project/patchling/#history) lists published versions. This guide covers 0.10.2. Check for `--check` and `--local-only` in `patchling-apply --help` before using the offline commands. To see your installed package’s actual defaults, run the following command.

```bash
python -c "import patchling as p; print(p.__version__, p.DEFAULT_MODEL, p.DEFAULT_FILTER_MODEL)"
```

## Install from source

```bash
git clone https://github.com/255BITS/patchling-py.git
cd patchling-py
python -m pip install -e .
python examples/usage_example.py
```

The example uses a recorded completion. For development dependencies, see [contributing](development/contributing.md).

If the JavaScript checkout `patchling/` sits beside `patchling-py/`, run Python examples from inside `patchling-py/`. With an editable install, running Python from their shared parent can import the JavaScript directory as an empty namespace. If `patchling.__version__` or `smartapply` is missing, run `python -c "import patchling; print(patchling.__file__)"`. A working source install points to `patchling-py/patchling/__init__.py`. If it prints `None`, change directories and start a fresh Python process.

## Configuration

To use OpenAI directly with this source version, set `OPENAI_API_KEY` and pass [`--openai`](cli.md#direct-openai) or [`openai_options()`](api.md#openai_options). The default provider setup below stays independent.

A clean local patch does not need a key. Generation, relevance checks and provider-assisted repairs send content to the configured provider and may incur charges. Set a key through your shell or secret manager. The following commands show the variable names with placeholders.

On Linux or macOS, use a shell such as Bash.

```bash
export PATCHLING_LLM_API_KEY='your-provider-key'
export PATCHLING_MODEL='tencent/hy4-flash'
```

On Windows, use PowerShell.

```powershell
$env:PATCHLING_LLM_API_KEY = 'your-provider-key'
$env:PATCHLING_MODEL = 'tencent/hy4-flash'
```

By default the endpoint is [NanoGPT](https://nano-gpt.com/api) at `https://nano-gpt.com/api/v1/`. To use an OpenAI-compatible endpoint, set `PATCHLING_LLM_BASE_URL` to its API base, including the version path if required. Choose model IDs the endpoint supports for each role you use.

| Role | Setting | Explicit override |
| --- | --- | --- |
| Generation | `PATCHLING_MODEL` | `generate_diff(..., model=...)` or `patchling --model` |
| Library repair | `PATCHLING_MODEL` | `smartapply(..., model=...)` |
| CLI repair | `PATCHLING_SMARTAPPLY_MODEL` | `patchling --applymodel` or `patchling-apply --model` |
| Relevance | `PATCHLING_FILTER_MODEL` | `filter_relevant(..., model=...)` or `patchling --filter-model` |

All four roles default to [Hy4 Flash](https://nano-gpt.com/models/text/tencent/hy4-flash) (`tencent/hy4-flash`) in Patchling 0.10.2. CLI repair and relevance each have their own setting. Changing `PATCHLING_MODEL` alone leaves those defaults intact. To keep the previous defaults, set all three model variables to `xiaomi/mimo-v2.6-flash`. See [choosing a model](https://github.com/255BITS/patchling-py#choosing-a-model) for context.

The CLI repairs edits only with [`--repair`, `--model-first`](cli.md#choose-how-edits-are-merged), `--dumb` or `--repair-pending`. Setting its model does not turn repairs on. The repair step also accepts `PATCHLING_SMARTAPPLY_API_KEY` and `PATCHLING_SMARTAPPLY_BASE_URL`. Omitted values inherit the corresponding `PATCHLING_LLM_*` settings. When changing providers, ensure each key belongs to its endpoint.

Passing `api_key=""` disables the configured key for that call. Built-in clients stop before sending a request if the key is blank or missing. The library only checks this when it needs a provider. To rule out a request in `smartapply`, pass `local_only=True`. In 0.9.6, the OpenAI SDK can fall back to `OPENAI_API_KEY` if the Patchling key is missing. Supply the key for your chosen endpoint explicitly.

## Optional token counting

```bash
python -m pip install 'patchling[tokens]'
```

This enables `tiktoken` counts with `o200k_base` for generation diagnostics, CLI estimates and repair sizing. The encoding downloads on first use. If loading fails, Patchling falls back to an estimate for the rest of the process. The relevance filter and `build_environment` always estimate one token per four Unicode code points, rounded up.

Continue to the [quickstart](quickstart.md) for your first patch.
