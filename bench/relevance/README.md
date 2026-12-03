# Relevance-filter benchmark

Compare `filter_relevant` with sending every file in a repository to `generate_diff`.

You supply:

- a repo path (scanned with the same `.gitignore` / `.gptignore` rules as the CLI)
- the task, in plain language
- a hand-labeled list of files that are actually relevant

The script reports precision, recall, and F1. Paths in the label list that the scan did not see are listed separately and are not counted as false negatives. Every other file is treated as not relevant, so an extra `yes` is a false positive.

It also reports tokens and estimated cost against sending the whole tree. Prices are USD per million tokens and default to placeholders (`--filter-input-price`, `--filter-output-price`, `--diff-input-price`, `--diff-output-price`). Replace them with the prices for the models you run. `smartapply` does not report usage, so its tokens are not in the total.

With a live key it then runs `generate_diff` and `smartapply` twice: once on every file, once on the files the filter kept. Both diffs are applied back onto the original tree (files the filter dropped stay untouched) and the script reports whether the diffs match, how similar they are, and which paths ended up with different contents. The JSON report stores each pipeline's diff text and applied file map. If one `generate_diff` or `smartapply` call fails, that error is recorded and the other pipeline is still written; the script does not stop.

## Run

Live calls are gated. Nothing is sent unless `LIVE_LLM=1` and `PATCHLING_LLM_API_KEY` are set (same key and `PATCHLING_LLM_BASE_URL` as the rest of the library).

```bash
export LIVE_LLM=1
export PATCHLING_LLM_API_KEY='your-key'

python bench/relevance/run.py \
  --repo /path/to/repo \
  --task "Add structured logging to the API handlers" \
  --labels bench/relevance/labels.example.json \
  --filter-model xiaomi/mimo-v2.6-flash \
  --output report.json
```

Labels are either a JSON list, a JSON object with a `relevant` array, or a text file with one path per line (`#` comments are ignored). Paths are relative to the repo root.

`--skip-diff` scores the filter only. Filter usage comes from the classifier responses. The diff comparison uses estimated input sizes and omits diff completions. `--decisions report.json` rescores a saved decision list; together with `--skip-diff` this does not call a model and does not require `LIVE_LLM`.

`--cache path.json` is the on-disk relevance cache (prompt version, model, output-token limit, the effort actually sent, task, file path, mode, preview note, and the body sent). Clear yes/no answers are stored. A cache read error is a miss and the model is called. The default filter model is `xiaomi/mimo-v2.6-flash`. The printed summary counts every file included because the answer was empty or malformed or the call failed after retries.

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
