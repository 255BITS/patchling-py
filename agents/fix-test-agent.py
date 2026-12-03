#!/usr/bin/env python3
"""From the patchling-py checkout, review proposed fixes and run pytest."""

import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from patchling import transform


def test_failure():
    run = subprocess.run([sys.executable, "-m", "pytest"], capture_output=True, text=True)
    if run.returncode:
        return run.stdout + run.stderr or f"pytest exited with {run.returncode}"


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


def main():
    failure = test_failure()
    if failure is None:
        print("All tests passed.")
        return 0

    # Only include tracked project sources and tests in the generation prompt.
    names = subprocess.check_output(["git", "ls-files", "-z", "--", "patchling", "tests"])
    files = {}
    for name in os.fsdecode(names).split("\0"):
        path = Path(name)
        if python_source(name) and path.is_file() and path.resolve() == Path.cwd() / path:
            files[name] = path.read_bytes().decode()

    applied = files

    def verify(candidate):
        nonlocal applied
        patch = candidate_patch(applied, candidate)
        if patch:
            # Escape terminal control characters in untrusted generated text.
            print("".join(c if c.isprintable() or c in "\n\t" else ascii(c)[1:-1]
                          for c in patch.decode()))
            try:
                approved = input("Apply these edits to this checkout and run pytest? [y/N] ")
            except EOFError:
                approved = ""
            if approved.lower().strip() != "y":
                raise SystemExit("Stopped before applying these edits.")
            # git apply validates every hunk and path before updating the checkout.
            subprocess.run(["git", "apply", "-p2", "--whitespace=nowarn", "-"],
                           input=patch, check=True)
            applied = candidate
        return test_failure()

    result = transform(files, "Fix the failing tests. Edit Python files under patchling/ "
                       "or tests/.\n\n" + failure, verify=verify)
    if result.verified:
        print(f"Tests passed after {len(result.log)} round(s).")
        return 0
    print(f"Tests still fail after {len(result.log)} rounds.\n{result.log[-1].error}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
