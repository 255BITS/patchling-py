#!/usr/bin/env python3
"""Benchmark the relevance filter against a hand-labeled relevant-file list.

Reports precision/recall, token use and estimated cost versus sending every
file, then runs generate_diff + smartapply both ways and compares the diffs.

Live model calls require LIVE_LLM=1 and PATCHLING_LLM_API_KEY. Scoring a
previously saved decisions file with --skip-diff does not.

    python bench/relevance/run.py \\
        --repo /path/to/repo \\
        --task "Add structured logging to the API handlers" \\
        --labels bench/relevance/labels.example.json \\
        --output report.json
"""

from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import sys

# Allow `python bench/relevance/run.py` to import the sibling metrics module.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import metrics  # noqa: E402


# Placeholder USD-per-million prices. Override them with the flags below;
# they are not a quote from any provider.
DEFAULT_FILTER_INPUT_PRICE = 0.10
DEFAULT_FILTER_OUTPUT_PRICE = 0.40
DEFAULT_DIFF_INPUT_PRICE = 1.25
DEFAULT_DIFF_OUTPUT_PRICE = 10.0


def load_repo_files(repo: str) -> dict:
    """Scan the supplied root with the CLI's ignore rules."""
    from patchling import load_project_files

    repo = os.path.abspath(repo)
    pairs = load_project_files(repo, repo)
    files = {}
    for path, content in pairs:
        rel = os.path.relpath(path, repo).replace(os.sep, "/")
        files[rel] = content
    return files


def context_tokens(files: dict, task: str) -> int:
    from patchling import build_environment
    from patchling.relevance import count_tokens

    return count_tokens(build_environment(files)) + count_tokens(task)


def generate_diff_with_usage(files, task, model, api_key, base_url):
    """Same prompt as generate_diff, plus the token usage that function discards."""
    from patchling.core import build_environment, call_llm_for_diff

    environment = build_environment(files)
    system_prompt = 'Output a full unified git diff into a "```diff" block.'
    _full, diff, prompt_tokens, completion_tokens, total_tokens = call_llm_for_diff(
        system_prompt,
        task,
        environment,
        model,
        temperature=1.0,
        max_tokens=32000,
        api_key=api_key,
        base_url=base_url,
    )
    usage = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
    }
    return diff, usage


def run_pipeline(files, task, diff_model, apply_model, api_key, base_url, *, apply_to=None):
    """Run generate_diff and smartapply.

    A failure in either step is recorded on the returned dict. The other
    pipeline, and this report, keep going.
    """
    from patchling import parse_diff_per_file, smartapply

    empty_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    diff, usage = None, empty_usage
    try:
        diff, usage = generate_diff_with_usage(files, task, diff_model, api_key, base_url)
        if not parse_diff_per_file(diff):
            raise ValueError("No file edits in the generated proposal.")
        original = files if apply_to is None else apply_to
        applied = smartapply(diff, dict(original), model=apply_model, api_key=api_key, base_url=base_url)
    except Exception as exc:
        status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
        return {
            "diff": diff,
            "applied": None,
            "usage": usage,
            "error": f"{type(exc).__name__}: {exc}",
            "status": status,
        }
    return {"diff": diff, "applied": applied, "usage": usage, "error": None, "full_tree": apply_to is not None}


def _as_pipeline(value):
    """Accept the dict from ``run_pipeline`` or a legacy ``(diff, usage, applied)`` tuple."""
    if value is None:
        return None
    if isinstance(value, dict):
        usage = value.get("usage") or {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
        }
        return {
            "diff": value.get("diff"),
            "applied": value.get("applied"),
            "usage": usage,
            "error": value.get("error"),
            "full_tree": value.get("full_tree", False),
        }
    diff, usage, applied = value
    return {"diff": diff, "applied": applied, "usage": usage, "error": None}


def load_saved_decisions(path: str, files, task) -> list:
    with open(path, "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    if isinstance(payload, dict):
        if payload.get("task", task) != task:
            raise ValueError("Saved decisions are for a different task.")
        payload = payload.get("decisions")
    if not isinstance(payload, list):
        raise ValueError(f"{path} is not a relevance-decisions JSON file")
    seen = set()
    for row in payload:
        if not isinstance(row, dict) or not isinstance(row.get("path"), str) or row.get("decision") not in ("yes", "no"):
            raise ValueError("Each saved decision must have a path and a yes or no decision.")
        name = row["path"] = metrics.norm_path(row["path"])
        if name in seen or name not in files:
            raise ValueError(f"Duplicate or unknown decision path: {name}")
        seen.add(name)
        for field in ("prompt_tokens", "completion_tokens"):
            value = row.get(field, 0)
            if type(value) is not int or value < 0:
                raise ValueError(f"Invalid {field} for {name}.")
    if len(seen) != len(files):
        raise ValueError("Saved decisions do not cover this scan. Use the original checkout or rerun the filter.")
    return payload


def filter_usage_from_decisions(decisions) -> dict:
    prompt = 0
    completion = 0
    for decision in decisions:
        cached = bool(decision.get("cached", False)) if isinstance(decision, dict) else bool(decision.cached)
        if cached:
            continue
        if isinstance(decision, dict):
            prompt += int(decision.get("prompt_tokens") or 0)
            completion += int(decision.get("completion_tokens") or 0)
        else:
            prompt += int(decision.prompt_tokens or 0)
            completion += int(decision.completion_tokens or 0)
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}


def _failed_open_count(decisions) -> int:
    count = 0
    for decision in decisions:
        if isinstance(decision, dict):
            if decision.get("failed_open"):
                count += 1
        elif getattr(decision, "failed_open", False):
            count += 1
    return count


def yes_files(files: dict, decisions) -> dict:
    kept = {}
    for decision in decisions:
        path = decision["path"] if isinstance(decision, dict) else decision.path
        decision_value = decision["decision"] if isinstance(decision, dict) else decision.decision
        if decision_value == "yes" and path in files:
            kept[path] = files[path]
    return kept


def build_report(
    *,
    repo,
    task,
    decisions,
    relevant,
    files,
    prices,
    filter_model,
    diff_full=None,
    diff_filtered=None,
):
    """Assemble precision/recall, token, and cost figures.

    ``diff_full`` / ``diff_filtered`` are optional pipeline dicts (or legacy
    ``(diff, usage, applied)`` tuples). Applied maps are merged onto ``files``
    before the quality comparison. A pipeline that raised is stored with
    ``error`` set; its diff and applied files are kept when that step succeeded.
    """
    score = metrics.score_decisions(decisions, relevant)
    kept = yes_files(files, decisions)
    full_context = context_tokens(files, task)
    filtered_context = context_tokens(kept, task)
    filter_usage = filter_usage_from_decisions(decisions)

    # Input-only estimate used when the diff pipelines have not been run.
    # Output tokens are unknown until generate_diff actually returns.
    estimated_full_diff = {"prompt_tokens": full_context, "completion_tokens": 0}
    estimated_filtered_diff = {"prompt_tokens": filtered_context, "completion_tokens": 0}
    full_diff_usage = estimated_full_diff
    filtered_diff_usage = estimated_filtered_diff
    output_tokens_included = False
    quality = None

    full_pipeline = _as_pipeline(diff_full)
    filtered_pipeline = _as_pipeline(diff_filtered)
    if full_pipeline is not None and filtered_pipeline is not None:
        full_diff_usage = full_pipeline["usage"]
        filtered_diff_usage = filtered_pipeline["usage"]
        both_ok = full_pipeline["error"] is None and filtered_pipeline["error"] is None
        output_tokens_included = both_ok
        if (
            both_ok
            and full_pipeline["applied"] is not None
            and filtered_pipeline["applied"] is not None
        ):
            # Legacy reports supplied subset maps. New runs apply both
            # proposals to the full original, including unselected deletions.
            selected = files if filtered_pipeline.get("full_tree") else kept
            merged_filtered = metrics.merge_applied(files, selected, filtered_pipeline["applied"])
            merged_full = metrics.merge_applied(files, files, full_pipeline["applied"])
            quality = metrics.compare_outcomes(
                files,
                merged_full,
                merged_filtered,
                full_pipeline["diff"],
                filtered_pipeline["diff"],
            )

    full_cost = metrics.pipeline_cost({"prompt_tokens": 0, "completion_tokens": 0}, full_diff_usage, prices)
    filtered_cost = metrics.pipeline_cost(filter_usage, filtered_diff_usage, prices)
    comparison = metrics.cost_comparison(full_cost["total"], filtered_cost["total"])
    if any(p and p["error"] for p in (full_pipeline, filtered_pipeline)):
        comparison = None

    return {
        "repo": repo,
        "task": task,
        "filter_model": filter_model,
        "files_total": len(files),
        "files_kept": len(kept),
        "score": score,
        "tokens": {
            "filter": filter_usage,
            "full_context_estimate": full_context,
            "filtered_context_estimate": filtered_context,
            "context_tokens_avoided": full_context - filtered_context,
            "generate_diff_full": full_diff_usage,
            "generate_diff_filtered": filtered_diff_usage,
            "output_tokens_included": output_tokens_included,
            "note": (
                "smartapply does not report token usage, so it is omitted. "
                "Context estimates count the environment string plus the task "
                "and are a lower bound on the generate_diff prompt."
            ),
        },
        "cost": {
            "prices_usd_per_million": prices,
            "full_pipeline": full_cost,
            "filtered_pipeline": filtered_cost,
            "comparison": comparison,
            "note": "Prices are the estimates passed on the command line, not a provider invoice.",
        },
        "failed_open": _failed_open_count(decisions),
        "diff_quality": quality,
        "pipelines": {
            "full": full_pipeline,
            "filtered": filtered_pipeline,
        },
        "decisions": [
            decision if isinstance(decision, dict) else decision.to_dict() for decision in decisions
        ],
    }


def format_report(report: dict) -> str:
    score = report["score"]
    tokens = report["tokens"]
    cost = report["cost"]
    lines = [
        "Relevance benchmark",
        f"  repo: {report['repo']}",
        f"  task: {report['task']}",
        f"  filter model: {report['filter_model']}",
        (
            f"  files: {report['files_kept']} kept / {report['files_total']} seen"
            + (f", {report['failed_open']} failed open" if report.get("failed_open") else "")
        ),
        (
            f"  precision: {score['precision']:.3f}  "
            f"recall: {score['recall']:.3f}  f1: {score['f1']:.3f}"
        ),
        (
            f"  tokens: filter {tokens['filter']['total_tokens']}, "
            f"full context {tokens['full_context_estimate']}, "
            f"filtered context {tokens['filtered_context_estimate']}, "
            f"avoided {tokens['context_tokens_avoided']}"
        ),
    ]
    if report.get("diff_model"):
        lines.append(f"  generation: {report['diff_model']}  repair: {report['apply_model']}")
    if cost["comparison"]:
        lines.append(f"  est. cost: full ${cost['comparison']['full']:.6f}, "
                     f"filtered ${cost['comparison']['filtered']:.6f}, "
                     f"savings ${cost['comparison']['savings']:.6f}")
    else:
        lines.append("  cost comparison unavailable because a pipeline failed")
    if score["false_positives"]:
        lines.append("  false positives: " + ", ".join(score["false_positives"]))
    if score["false_negatives"]:
        lines.append("  false negatives: " + ", ".join(score["false_negatives"]))
    if score["missing_labels"]:
        lines.append("  labels missing from the repo scan: " + ", ".join(score["missing_labels"]))
    pipelines = report.get("pipelines") or {}
    pipeline_errors = []
    for label in ("full", "filtered"):
        pipeline = pipelines.get(label)
        if pipeline and pipeline.get("error"):
            pipeline_errors.append(f"  {label} pipeline: {pipeline['error']}")
    lines.extend(pipeline_errors)
    quality = report.get("diff_quality")
    if quality:
        lines.append(
            f"  diff similarity: {quality['diff_similarity']:.3f}  "
            f"exact diff: {quality['diff_exact_match']}  "
            f"exact apply: {quality['applied_exact_match']}  "
            f"changed-path jaccard: {quality['changed_path_jaccard']:.3f}"
        )
        if quality["content_mismatches"]:
            lines.append("  apply mismatches: " + ", ".join(quality["content_mismatches"]))
    elif pipeline_errors:
        lines.append("  diff comparison: unavailable because a pipeline failed")
    elif report["tokens"]["output_tokens_included"] is False:
        lines.append("  diff comparison: skipped (cost above uses input-token estimates only)")
    return "\n".join(lines)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(allow_abbrev=False, description="Benchmark patchling's relevance filter.")
    parser.add_argument("--repo", required=True, help="Repository directory to scan (respects .gitignore).")
    parser.add_argument("--task", required=True, help="Natural-language task the filter and the diff share.")
    parser.add_argument("--labels", required=True, help="Hand-labeled relevant files: JSON or one path per line.")
    parser.add_argument("--filter-model", default=None, help="Cheap model for filter_relevant.")
    parser.add_argument("--diff-model", default=None, help="Model for generate_diff. Defaults to PATCHLING_MODEL.")
    parser.add_argument("--apply-model", default=None, help="Model for smartapply. Defaults to the diff model.")
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument("--cache", default=None, help="On-disk relevance cache path.")
    parser.add_argument(
        "--decisions",
        default=None,
        help="Reuse saved decisions. Add --skip-diff to avoid generation and repair requests.",
    )
    parser.add_argument(
        "--skip-diff",
        action="store_true",
        help="Do not run generate_diff + smartapply. Cost uses input-token estimates.",
    )
    parser.add_argument("--output", default=None, help="Create a new JSON report. Can include all project text.")
    parser.add_argument("--filter-input-price", type=float, default=DEFAULT_FILTER_INPUT_PRICE)
    parser.add_argument("--filter-output-price", type=float, default=DEFAULT_FILTER_OUTPUT_PRICE)
    parser.add_argument("--diff-input-price", type=float, default=DEFAULT_DIFF_INPUT_PRICE)
    parser.add_argument("--diff-output-price", type=float, default=DEFAULT_DIFF_OUTPUT_PRICE)
    args = parser.parse_args(argv)
    if not args.task.strip() or args.concurrency < 1:
        parser.error("Supply a non-empty task and a positive concurrency.")
    if any(not math.isfinite(v) or v < 0 for k, v in vars(args).items() if k.endswith("_price")):
        parser.error("Prices must be finite, non-negative numbers.")
    if args.decisions is not None and args.cache is not None:
        parser.error("Use --cache with a live filter or --decisions for saved judgments.")
    return args


def prepare_inputs(args):
    from patchling.core import _check_filter_output

    root = Path(args.repo).resolve()
    if not root.is_dir():
        raise ValueError(f"Repository directory not found: {args.repo}")
    with open(args.labels, "r", encoding="utf-8") as handle:
        relevant = metrics.parse_label_list(handle.read(), filename=args.labels)
    paths = [Path(value) for value in (args.labels, args.decisions, args.output, args.cache) if value is not None]
    reserved = {path.resolve() for path in paths}
    if len(reserved) != len(paths):
        raise ValueError("Choose separate paths for labels, saved decisions, the cache and the report.")
    if args.cache is not None:
        _check_filter_output(Path(args.cache), "--cache", cache=True)
        Path(args.cache).parent.mkdir(exist_ok=True, parents=True)
    if args.output is not None:
        if os.path.lexists(args.output) or not args.output:
            raise ValueError(f"Choose a new --output path. Refusing to overwrite {args.output}.")
        Path(args.output).parent.mkdir(exist_ok=True, parents=True)
    files = {path: content for path, content in load_repo_files(args.repo).items() if root / path not in reserved}
    if not files:
        raise ValueError("The repository scan found no source files to compare.")
    saved = load_saved_decisions(args.decisions, files, args.task) if args.decisions is not None else None
    return relevant, files, saved


def main(argv=None) -> int:
    args = parse_args(argv)
    needs_live_filter = args.decisions is None
    needs_live_diff = not args.skip_diff
    if (needs_live_filter or needs_live_diff) and os.environ.get("LIVE_LLM") != "1":
        print(
            "Set LIVE_LLM=1 to run the relevance benchmark against a live model. "
            "Scoring a saved decisions file offline is allowed with --decisions --skip-diff.",
            file=sys.stderr,
        )
        return 2
    if (needs_live_filter or needs_live_diff) and not os.getenv("PATCHLING_LLM_API_KEY", "").strip():
        print("PATCHLING_LLM_API_KEY is not set.", file=sys.stderr)
        return 2

    try:
        relevant, files, saved = prepare_inputs(args)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Cannot prepare benchmark inputs. {exc}", file=sys.stderr)
        return 2
    api_key = os.getenv("PATCHLING_LLM_API_KEY")
    from patchling import filter_relevant, resolve_base_url
    from patchling.core import resolve_model
    base_url = resolve_base_url()

    if saved is not None:
        decisions = saved
        filter_model = "saved-decisions"
    else:
        try:
            result = filter_relevant(
                files, args.task, model=args.filter_model, concurrency=args.concurrency, cache=args.cache,
                api_key=api_key, base_url=base_url,
            )
        except Exception as exc:
            print(f"Filter failed. No diff requested. {exc}", file=sys.stderr)
            return 1
        if result.rejected_status:
            print(f"Filter rejected (HTTP {result.rejected_status}). No diff requested.", file=sys.stderr)
            return 1
        decisions = [decision.to_dict() for decision in result.decisions]
        filter_model = result.model
        print(
            f"Filter kept {len(result.files)}/{len(files)} files "
            f"({result.billed_tokens} billed tokens, {len(result.failed_open)} failed open)."
        )

    attempted = [d for d in decisions if d.get("skipped_reason") in (None, "truncated")]
    if attempted and all(d.get("failed_open") for d in attempted):
        print("All filter responses were uncertain. No comparison or diff requested.", file=sys.stderr)
        return 1
    diff_model = apply_model = None
    diff_full = diff_filtered = None
    if not args.skip_diff:
        diff_model = resolve_model(args.diff_model)
        apply_model = args.apply_model or os.getenv("PATCHLING_SMARTAPPLY_MODEL") or diff_model
        kept = yes_files(files, decisions)
        print(f"Generating with {diff_model} on all {len(files)} files and applying with {apply_model} if needed.")
        diff_full = run_pipeline(files, args.task, diff_model, apply_model, api_key, base_url, apply_to=files)
        if diff_full.get("status") in (401, 402, 403):
            diff_filtered = {"error": f"Skipped after HTTP {diff_full['status']} on the full project."}
        else:
            print(f"Generating on {len(kept)} selected files and applying to the original {len(files)}.")
            diff_filtered = run_pipeline(kept, args.task, diff_model, apply_model, api_key, base_url, apply_to=files)

    prices = {
        "filter_input": args.filter_input_price,
        "filter_output": args.filter_output_price,
        "diff_input": args.diff_input_price,
        "diff_output": args.diff_output_price,
    }
    report = build_report(
        repo=os.path.abspath(args.repo),
        task=args.task,
        decisions=decisions,
        relevant=relevant,
        files=files,
        prices=prices,
        filter_model=filter_model,
        diff_full=diff_full,
        diff_filtered=diff_filtered,
    )
    report.update(diff_model=diff_model, apply_model=apply_model)
    text = format_report(report)
    print(text)
    if args.output:
        from patchling.core import _save_new_text
        try:
            _save_new_text(Path(args.output), json.dumps(report, indent=2) + "\n")
        except OSError as exc:
            print(f"Could not save the benchmark. {exc}", file=sys.stderr)
            return 1
        print(f"Wrote {args.output}")
    return int(any(p and p.get("error") for p in (diff_full, diff_filtered)))


if __name__ == "__main__":
    sys.exit(main())
