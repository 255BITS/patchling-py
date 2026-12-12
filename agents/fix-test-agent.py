#!/usr/bin/env python3
"""From the patchling-py checkout, review proposed fixes and run pytest."""

import argparse
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from patchling import build_environment, generate_diff, parse_diff_per_file, resolve_api_key, smartapply


def test_failure():
    run = subprocess.run([sys.executable, "-m", "pytest"], capture_output=True, text=True)
    if run.returncode:
        return (run.stdout + run.stderr)[-4000:] or f"pytest exited with {run.returncode}"


def python_source(name):
    path = Path(name)
    return (
        len(path.parts) >= 2
        and path.parts[0] in ("patchling", "tests")
        and path.suffix == ".py"
        and name == path.as_posix()
        and ".." not in path.parts
    )


def candidate_patch(before, after):
    """Diff the actual smartapply result, including file creations and deletions."""
    if not all(map(python_source, after)):
        raise ValueError("Only Python files under patchling/ and tests/ may be edited")
    with TemporaryDirectory() as tmp:
        for side, files in (("before", before), ("after", after)):
            root = Path(tmp, side)
            root.mkdir()
            for name, content in files.items():
                if before.get(name) != after.get(name):
                    path = root / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(content.encode())
        run = subprocess.run(
            ["git", "diff", "--no-index", "--no-color", "--no-ext-diff", "--no-textconv",
             "--no-renames", "--src-prefix=a/", "--dst-prefix=b/", "before", "after"],
            cwd=tmp, stdout=subprocess.PIPE,
        )
        if run.returncode not in (0, 1):
            run.check_returncode()
        return run.stdout


def check_targets(names, snapshot):
    """Stop before repair or writing if the checked-out target is no longer the reviewed one."""
    for name in names:
        if not python_source(name):
            raise ValueError(f"Outside patchling/ and tests/ Python files: {name!r}")
        path = Path(name)
        if path.resolve() != Path.cwd() / path:
            raise ValueError(f"Cannot edit a redirected path: {name!r}")
        current = path.read_bytes().decode() if path.exists() else None
        if current != snapshot.get(name):
            raise ValueError(f"File changed or is outside the snapshot: {name!r}. Review it and rerun.")


def main(*, live=False):
    failure = test_failure()
    if failure is None:
        print("All tests passed.")
        return 0
    if not live:
        print(failure, file=sys.stderr)
        print("Checks failed. Use --live to request a fix. No files sent.")
        return 1
    if not (resolve_api_key() or "").strip():
        raise SystemExit("Set PATCHLING_LLM_API_KEY before requesting a fix.")

    names = subprocess.check_output(["git", "ls-files", "-z", "--", "patchling", "tests"])
    files = {}
    for name in os.fsdecode(names).split("\0"):
        path = Path(name)
        if python_source(name) and path.is_file() and path.resolve() == Path.cwd() / path:
            files[name] = path.read_bytes().decode()
    if not files:
        raise SystemExit("No tracked Python files under patchling/ or tests/. Run from the checkout root.")

    # Only an approved edit followed by a failing check starts another round.
    # Scope errors, provider failures and rejected writes must stop immediately.
    for attempt in range(1, 4):
        print(f"Round {attempt}/3. Requesting a fix using {len(files)} Python files and the pytest log tail.")
        goal = "Fix the failing tests. Edit Python files under patchling/ or tests/.\n\n" + failure
        diff = generate_diff(build_environment(files), goal)
        targets = [path for path, _ in parse_diff_per_file(diff)]
        if not targets:
            raise SystemExit("No file patches returned. Stopped before applying.")
        check_targets(targets, files)
        candidate = smartapply(diff, files)
        patch = candidate_patch(files, candidate)
        if not patch:
            raise SystemExit("The proposed fix made no changes.")
        print("".join(c if c.isprintable() or c in "\n\t" else ascii(c)[1:-1] for c in patch.decode()))
        try:
            approved = input("Apply these edits to this checkout and run pytest? [y/N] ")
        except EOFError:
            approved = ""
        if approved.lower().strip() != "y":
            raise SystemExit("Stopped before applying these edits.")
        check_targets(targets, files)
        subprocess.run(["git", "apply", "-p2", "--whitespace=nowarn", "-"], input=patch, check=True)
        files = candidate
        failure = test_failure()
        if failure is None:
            print(f"Tests passed after {attempt} round(s).")
            return 0
    print(f"Tests still fail after 3 rounds. Approved edits remain in the checkout.\n{failure}")
    return 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--live", action="store_true",
                        help="On failure, send tracked Python sources and the pytest log tail for up to three rounds.")
    try:
        sys.exit(main(live=parser.parse_args().live))
    except Exception as exc:
        raise SystemExit(f"Stopped. {exc} Check the checkout for previously approved edits.") from None
