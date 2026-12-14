"""Compare Luna chat and Decisions on the public Patchling Examples corpus.

First install this checkout. Only --live reads OPENAI_API_KEY and sends data.
Use --replay to score the saved probabilities at other thresholds offline.
"""

import argparse
import json
import os
import time
from pathlib import Path


def fixtures(examples):
    """Use the manifest's explicit small examples. Never scan the checkout."""
    projects = (examples / "relevance/projects").resolve(strict=True)
    corpus = json.loads((examples / "relevance/corpus.json").read_text(encoding="utf-8"))
    for project in corpus["projects"]:
        root = (examples / project["root"]).resolve(strict=True)
        if not root.is_relative_to(projects):
            raise ValueError("Project outside relevance/projects")
        files = {}
        for name in project["files"]:
            path = (root / name).resolve(strict=True)
            if not path.is_relative_to(root) or any(p.startswith(".") for p in path.relative_to(root).parts):
                raise ValueError("Unexpected file in the example manifest")
            files[name] = path.read_text(encoding="utf-8")
        for task in project["tasks"]:
            if not set(task["relevant"]).issubset(files):
                raise ValueError("Missing labelled file")
            yield project["id"], task, files


def measure(examples, out, concurrency):
    from patchling import filter_relevant

    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not key:
        raise ValueError("Set OPENAI_API_KEY for live measurement")
    # Alternate order to reduce warm-up bias. Do not send the labels or notes.
    for i, (project, task, files) in enumerate(fixtures(examples)):
        methods = ["chat", "decisions"]
        for api in methods[::1 if i % 2 else -1]:
            start = time.monotonic()
            result = filter_relevant(
                files, task["task"], api=api, model="gpt-6-luna",
                base_url="https://api.openai.com/v1", api_key=key,
                reasoning_effort="none" if api == "chat" else None,
                max_attempts=1, concurrency=concurrency, timeout=40,
            )
            row = {
                "api": api, "project": project, "task": task["id"],
                "seconds": round(time.monotonic() - start, 3),
                "input": result.billed_prompt_tokens,
                "output": result.billed_completion_tokens,
                "files": [{
                    "name": d.path, "bytes": len(files[d.path].encode()),
                    "label": d.path in task["relevant"], "keep": d.path in result.files,
                    "probability": d.probability, "failed_open": d.failed_open,
                } for d in result.decisions],
            }
            print(json.dumps(row), file=out, flush=True)
            if result.rejected_status:
                raise RuntimeError(f"Provider rejected filter with HTTP {result.rejected_status}")


def score(rows, threshold):
    def keep(f):
        p = f["probability"]
        return f["keep"] if p is None else p >= threshold

    files = [f for row in rows for f in row["files"]]
    included = [f for f in files if keep(f)]
    tp = sum(f["label"] for f in included)
    return {
        "tasks": len(rows), "files": len(files), "kept": len(included),
        "tp": tp, "fp": len(included) - tp,
        "fn": sum(f["label"] for f in files) - tp,
        "all_positives_kept": sum(all(keep(f) or not f["label"] for f in row["files"]) for row in rows),
        "bytes": sum(f["bytes"] for f in files), "kept_bytes": sum(f["bytes"] for f in included),
        "failed_open": sum(f["failed_open"] for f in files),
        "input": sum(row["input"] for row in rows), "output": sum(row["output"] for row in rows),
        "seconds": round(sum(row["seconds"] for row in rows), 3),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--live", type=Path, metavar="EXAMPLES", help="Send public fixture files to OpenAI, incurs charges")
    mode.add_argument("--replay", type=Path, metavar="JSONL", help="Only score existing results")
    parser.add_argument("--output", type=Path, help="New JSONL file for --live")
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--threshold", type=float, default=0.1)
    parser.add_argument("--project")
    args = parser.parse_args()
    if not 0 <= args.threshold <= 1:
        parser.error("--threshold must be between 0 and 1")
    if args.live:
        if not args.output:
            parser.error("Use --output with --live")
        with args.output.open("x", encoding="utf-8") as out:
            measure(args.live, out, args.concurrency)
    elif args.output:
        parser.error("--output requires --live")
    rows = [json.loads(line) for line in (args.replay or args.output).read_text(encoding="utf-8").splitlines()]
    if args.project:
        rows = [row for row in rows if row["project"] == args.project]
    if not rows:
        parser.error("No results to score")
    for api in ("chat", "decisions"):
        subset = [row for row in rows if row["api"] == api]
        print(api, json.dumps(score(subset, args.threshold)))


if __name__ == "__main__":
    main()
