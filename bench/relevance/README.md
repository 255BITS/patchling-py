# Relevance-filter benchmark

Compare `filter_relevant` with sending every file in a repository to `generate_diff`.

Supply a repository, a task in plain language and a hand-labeled list of relevant files. Use `--repo .` to scan the current directory. The runner rejects an empty path. The scanner uses the CLI’s `.gitignore` and `.gptignore` rules. It leaves out the specified labels, saved decisions, cache, cache lock directory and output report. Give each a separate path outside the project so other scans cannot include them.

The script reports precision, recall, and F1. Paths in the label list that the scan did not see are listed separately and are not counted as false negatives. Every other file is treated as not relevant, so an extra `yes` is a false positive.

It also reports tokens and estimated cost against sending the whole tree. Prices are USD per million tokens and default to placeholders (`--filter-input-price`, `--filter-output-price`, `--diff-input-price`, `--diff-output-price`). Replace them with the prices for the models you run. `smartapply` does not report usage, so its tokens are not in the total.

By default the benchmark requests two proposals. The first uses all files. The second uses just the files the filter kept. **Both proposals apply in memory to separate copies of the same full project.** A proposal can still change or delete a file omitted from the generation prompt. The report compares the diffs and the resulting files. No proposal is written to the source tree. A JSON report can include the entire source, so keep it private and use a new path.

## Run

Use the matching Patchling checkout, for example with `python -m pip install -e .` from the repository root.

| Flags | Possible provider calls |
| --- | --- |
| `--decisions previous.json --skip-diff` | None. Score a saved list against the same task and paths |
| `--skip-diff` | Relevance checks only |
| `--decisions previous.json` | Two generations and any repairs |
| Neither flag | Relevance checks, two generations and any repairs |

Live calls require `LIVE_LLM=1` and `PATCHLING_LLM_API_KEY`. Check `PATCHLING_LLM_BASE_URL` and prices before enabling them. The following command can send the entire scanned project. Replace the example labels with your own.

```bash
export LIVE_LLM=1
export PATCHLING_LLM_API_KEY='your-key'

python bench/relevance/run.py \
  --repo /path/to/repo \
  --task "Add structured logging to the API handlers" \
  --labels bench/relevance/labels.example.json \
  --filter-model tencent/hy4-flash \
  --output report.json
```

Labels are either a JSON list, a JSON object with a `relevant` array, or a text file with one path per line (`#` comments are ignored). Paths are relative to the repo root.

`--skip-diff` uses estimated generation input sizes and omits completion tokens. Live comparisons use reported generation usage. `--decisions` accepts a saved list or a JSON report with one yes or no decision per scanned path. It checks the task when the report includes it. Keep the same file contents when replaying. A matching path list cannot prove the texts are unchanged.

Use `--cache path.json` with a live filter to reuse clear answers. A miss can make a request. The runner refuses an unrelated or corrupt cache file. The filter and generation default to `xiaomi/mimo-v2.6-flash`. Choose different models with `--filter-model`, `--diff-model` and `--apply-model`. Repair inherits the generation model unless the apply flag or `PATCHLING_SMARTAPPLY_MODEL` overrides it.

Input errors exit `2`. A rejected filter or an entirely uncertain set of answers stops before generation and exits `1`. If generation or repair fails, the script saves the failure with any other results and exits `1`. It skips the second proposal after HTTP 401, 402 or 403. Partial runs do not report a cost saving or an exact match. A completed comparison exits `0` even when the results differ.

## Flask routes fixture

[flask-routes.json](flask-routes.json) pins the public Flask tree immediately before the change to display a route's host or subdomain. The labels identify the files requiring edits for this task. We reviewed the command implementation in `src/flask/cli.py`, the command tests in `tests/test_cli.py`, and the release note in `CHANGES.rst` against [Flask PR #5063](https://github.com/pallets/flask/pull/5063). All other scanned files are negatives under this edit-based definition.

For a live rerun with the measured prompt, install patchling-py from commit `7d8231a711ccdcf9fd685a5ddebb7be2be657bb5` in a separate checkout and run the commands below there. This commit includes the fixture and uses prompt version 3. Keep the output outside the Flask checkout so it cannot become a candidate on a repeat run.

```bash
labels=bench/relevance/flask-routes.json
flask_dir=$(mktemp -d)
git clone --quiet --no-checkout https://github.com/pallets/flask.git "$flask_dir"
git -C "$flask_dir" checkout --quiet --detach "$(jq -r .revision "$labels")"
LIVE_LLM=1 python bench/relevance/run.py --repo "$flask_dir" \
  --task "$(jq -r .task "$labels")" --labels "$labels" \
  --filter-model xiaomi/mimo-v2.6-flash --concurrency 4 --skip-diff --output flask-report.json
```

### Measured on 2026-12-03

On Flask `182ce3dd15dfa3537391c3efaf9c3ff407d134d4` and [patchling-py `7d8231a`](https://github.com/255BITS/patchling-py/commit/7d8231a711ccdcf9fd685a5ddebb7be2be657bb5), NanoGPT returned a classification and token usage for each of the 224 scanned files. All three labels were present. The filter kept 19 files, including all three edit targets. The other 16 were false positives under the edit-based label rule. No file failed open.

| Metric on this task | Result |
| --- | ---: |
| Recall | 3 / 3 (100%) |
| Precision | 3 / 19 (15.8%) |
| Classifier prompt tokens | 326,147 |
| Classifier completion tokens, including reasoning | 15,372 |
| Total classifier overhead | 341,519 tokens |
| Full-tree diff prompt | 331,234 tokens |
| Retained-files diff prompt | 36,509 tokens |

The classifier alone used **1.031×** the full-tree prompt. The classifier and retained-files prompt together used 378,028 tokens, **14.1% more** than the full-tree prompt. These comparisons use provider-reported counts for the same model. We measured the two diff prompts by sending the benchmark's usual messages with a one-token output cap. The ratios exclude those two completion tokens. We did not generate or apply a patch.

The run used prompt version 3, the default preview limits and a 1,024-token classifier output cap. Four files reached the preview limit. We used four concurrent requests and a fresh cache. NanoGPT rejected `reasoning_effort=low`, so all scored requests used the filter's fallback with that field omitted. Transport retries were disabled and the NanoGPT route prices were capped at $0.15 per million input tokens and $0.30 per million output tokens.

[Download the decisions and usage](flask-routes-2026-12-03.json). To reproduce the scores offline, run the command below from the patchling-py checkout containing the archived result, using the same Flask checkout and labels as above.

```bash
python bench/relevance/run.py --repo "$flask_dir" \
  --task "$(jq -r .task "$labels")" --labels "$labels" \
  --decisions bench/relevance/flask-routes-2026-12-03.json --skip-diff
```

The offline report's context sizes use the benchmark's characters-per-token estimate. The measured prompt counts are in `diff_prompt_probes` in the archived result.

## Compare OpenAI file selection

`compare_openai.py` compares GPT-6 Luna with chat effort `none` against the Decisions predicate using the same [public, hand-labeled examples](https://github.com/255BITS/patchling-examples/tree/6a9cbf220f95927d89703f415fa96236bd2eed78/relevance). Use a clean checkout of that commit. The live command uses `OPENAI_API_KEY`, sends all listed examples to OpenAI and incurs charges. Neither labels nor notes go to the model. No diffs are generated.

```bash
python bench/relevance/compare_openai.py --live ../patchling-examples --output ../observations.jsonl
python bench/relevance/compare_openai.py --replay ../observations.jsonl --threshold 0.3
python bench/relevance/compare_openai.py --replay ../observations.jsonl --project pantry
```

One run on 2026-12-14 with four concurrent checks per task yielded these results. The corpus contained 13 tasks and 245 file judgments covering 156,559 bytes of source. Each task used a single attempt per file with no cache hits or failed requests.

| Method | Required files kept | Extra files | Tasks with full recall | Source bytes kept | Filter input / output tokens | Elapsed |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Chat | 29/31 | 8 | 11/13 | 33,313 | 82,938 / 5,039 | 67.3 s |
| Decisions ≥ 0.30 | 30/31 | 15 | 12/13 | 41,480 | 113,786 / 0 | 14.9 s |
| Decisions ≥ 0.10 | 31/31 | 22 | 13/13 | 46,546 | same | same |

The 0.10 threshold was selected after inspecting this sample. Both Decisions rows use the same responses. At 0.30, the filter missed `ink/commands/add.py` for `reject-empty`. The lower cutoff recovered that dependency and sent more source downstream. The sample is small, and these are selection metrics only. Timing varies with network and provider load. Include the cost and success rate of the subsequent generation when choosing a setting.
