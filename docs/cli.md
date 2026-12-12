# Patchling CLI reference

```text
patchling "goal" [files or directories ...] [options]
```

Run from the project root. Paths are positional. Options can appear before, between or after them. Use `patchling --version` to inspect your installation and `patchling --help` to list its options. The legacy command is `gptdiff`.

## Preview, propose or write

| Command | Result |
| --- | --- |
| `patchling "goal" src/` | Prepares a text preview, copied to the clipboard if available or written to `prompt.txt` |
| `patchling "goal" src/ --call` | Asks the configured model for a proposal and saves a new `diff.patch` in the current directory |
| `patchling "goal" src/ --apply` | Generates a diff and attempts to write the edits directly to the project |

A plain preview skips diff generation. On macOS and Linux it tries `pbcopy`, `wl-copy` or `xclip` as appropriate. The file fallback can overwrite `prompt.txt`. The preview includes selected source text. It omits provider-specific formatting and image data. `--filter-relevant` can make model requests and `--prepend` with a URL fetches that URL, even in preview mode.

With `--call`, an existing `diff.patch` stops the command before generation. Move that file if you want another proposal. The command returns `1` on an empty response, no parsed file patch or save failure. It prints the proposal if a write fails after generation. Generating a patch does not establish that it applies. Inspect the target paths and contents.

```bash
patchling "Rename load_config to read_config" src/config.py tests/test_config.py --call
git apply --check diff.patch
```

After review, `git apply diff.patch` applies an exact Git-compatible patch. [`patchling-apply`](patchling-apply.md) supports provider-assisted repair. Avoid calling `patchling "goal" --apply` to apply a reviewed file because it **generates a fresh proposal**.

`--apply` takes precedence if both flags are present and skips writing `diff.patch`. Ordinary unified edits go through the CLI model applier, even if they would match locally. Deletions are local. A failed file or invalid patch returns status `1`. Successful writes to other paths can remain. See [exit status and recovery](patchling-apply.md#exit-status-and-recovery).

## Scope and options

With no paths, Patchling scans the current directory. Directory scans use built-in exclusions and patterns from `.gitignore` and `.gptignore` in the working directory. Files passed explicitly bypass these exclusions. Inspect the preview, especially for credentials and private text. Input paths select the generation context. A model can still propose edits to **other paths** in the project.

| Option | Behavior |
| --- | --- |
| `--model ID` | Generation model, overriding `PATCHLING_MODEL` |
| `--applymodel ID` | CLI apply model, overriding `PATCHLING_SMARTAPPLY_MODEL`. Independent of `--model` |
| `--temperature NUMBER` | Generation temperature, default `1.0` |
| `--max_tokens N` | Cap for generation and apply requests. By default generation uses 30,000 and repair sizes the output budget from the input |
| `--prepend VALUE` | Prefix system instructions with literal text, contents of a local file, or text fetched from an HTTP(S) URL |
| `--image PATH` | Add a base64-encoded image to generation. Repeat for multiple images |
| `--anthropic_budget_tokens N` | Thinking budget for direct Anthropic generation |
| `--nowarn` | Skip the confirmation for generation over 10,000 estimated tokens when no paths were specified |
| `--verbose` | Include diagnostics such as paths, prompts and raw model output. Logs may contain sensitive text |
| `--nobeep` | Disable completion alerts |

## Relevance filter

`--filter-relevant` asks a model to select files for generation. It can send every eligible path and its content or preview to that model. The filter can increase total cost. A malformed answer or exhausted request includes the file. Look at the decisions if you need to understand why something was kept. Filtering leaves the original file map available to `--apply`.

```bash
patchling "Add logging to the request handlers" src/ --filter-relevant \
  --filter-concurrency 4 --filter-decisions decisions.json --call
```

| Option | Behavior |
| --- | --- |
| `--filter-model ID` | Overrides `PATCHLING_FILTER_MODEL` |
| `--filter-concurrency N` | Maximum simultaneous checks, default 8 |
| `--filter-cache PATH` | Persist decisions to a JSON cache |
| `--filter-max-bytes N` / `--filter-max-tokens N` | Per-file input thresholds of 200,000 bytes and 12,000 estimated tokens. `0` disables that limit |
| `--filter-oversize MODE` / `--filter-binary MODE` | `include`, `exclude` or `truncate`. Defaults are `truncate` for oversize and `exclude` for binary |
| `--filter-skip-pattern GLOB` | Add a case-insensitive exclusion. Repeat for additional globs |
| `--filter-no-skip-generated` | Disable default exclusions for generated files and lockfiles |
| `--filter-decisions PATH` | Write per-file decisions as JSON |

Prompt version 4 uses 1,024 output tokens per check. The default effort is `none` for the exact IDs `xiaomi/mimo-v2.6-flash` and `xiaomi/mimo-v2.6-pro`, and `low` for other IDs. For request details and cache behavior, see [filter_relevant](api.md#filter_relevant).

## Environment variables

`PATCHLING_LLM_API_KEY` and `PATCHLING_LLM_BASE_URL` configure generation and filtering. The CLI apply step can use separate credentials and a separate endpoint with `PATCHLING_SMARTAPPLY_API_KEY` and `PATCHLING_SMARTAPPLY_BASE_URL`. See [configuration and model precedence](installation.md#configuration).

Generation, CLI repair and filtering each default to `xiaomi/mimo-v2.6-flash` in this source revision. To use the same alternative model for generation and CLI repair, set both model variables or pass both options.

```bash
patchling "Update the timeout" settings.py --model xiaomi/mimo-v2.6-pro \
  --applymodel xiaomi/mimo-v2.6-pro --apply
```
