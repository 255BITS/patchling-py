#!/usr/bin/env python3
"""Run a check once and optionally ask for a proposed fix. Never apply model output."""

import argparse
from pathlib import Path
import subprocess
import sys

from patchling import build_environment, generate_diff, parse_diff_per_file, resolve_api_key


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--file", type=Path, action="append", default=[], help="Project file to send (repeatable).")
    parser.add_argument("--live", action="store_true", help="On failure, send the selected files and log tail.")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="Check to run after --")
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("provide a check, e.g. -- python -m pytest -q")
    if args.live and not args.file:
        parser.error("choose the files to share with --file")
    if any(not path.resolve().is_relative_to(Path.cwd()) or not path.is_file() for path in args.file):
        parser.error("choose existing files inside the current project")

    try:
        result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
    except OSError as exc:
        parser.error(f"could not run the check. {exc}")
    print(result.stdout, file=sys.stderr, end="")
    if result.returncode == 0 or not args.live:
        return result.returncode
    try:
        if not (resolve_api_key() or "").strip():
            raise ValueError("Set PATCHLING_LLM_API_KEY for --live.")
        files = {p.resolve().relative_to(Path.cwd()).as_posix(): p.read_bytes().decode() for p in args.file}
        goal = "Fix the failing check. Edit only the supplied files.\n\nCheck output:\n" + result.stdout[-4000:]
        diff = generate_diff(build_environment(files), goal)
        targets = {path for path, _ in parse_diff_per_file(diff)}
        if not targets or not targets.issubset(files):
            raise ValueError("Expected a patch limited to the selected files.")
    except Exception as exc:
        print(f"No proposal. {exc}", file=sys.stderr)
    else:
        sys.stdout.buffer.write(diff.encode("utf-8"))
    # A proposal is not a passing check. Keep the failing status for automation.
    return result.returncode


if __name__ == "__main__":
    sys.exit(main())
