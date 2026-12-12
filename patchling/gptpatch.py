#!/usr/bin/env python3
"""
Command line tool to apply a unified diff directly to a file system.

Usage:
    gptpatch --diff "<diff text>"
    or
    gptpatch path/to/diff.patch

This tool uses the same patch-application logic as gptdiff.
"""

import sys
import argparse
from pathlib import Path
from patchling._diagnostics import cli_diagnostics
from patchling.core import apply_diff, smart_apply_patch, color_code_diff

def parse_arguments():
    from . import DEFAULT_MODEL, __version__

    parser = argparse.ArgumentParser(
        description="Apply a unified diff to files in a project."
    )
    parser.add_argument('--version', action='version', version=f'%(prog)s {__version__}')
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--diff",
        type=str,
        help="Unified diff text to apply (provide as a string)."
    )
    group.add_argument(
        "diff_file",
        nargs="?",
        help="Path to a file containing the unified diff."
    )
    parser.add_argument(
        "--project-dir",
        type=str,
        default=".",
        help="Project directory where the diff should be applied (default: current directory)."
    )
    parser.add_argument('--nobeep', action='store_false', dest='beep', default=True, help='Disable completion notification beep')
    parser.add_argument(
        "--model",
        dest="applymodel",
        type=str,
        default=None,
        help=f"Model for applying the diff (default: $PATCHLING_SMARTAPPLY_MODEL or {DEFAULT_MODEL})."
    )
    parser.add_argument(
        "--max_tokens",
        type=int,
        default=None,
        help="Maximum tokens for the LLM response. When omitted, smartapply sizes the budget to the input so parallel applies do not reserve a flat 30000-token balance."
    )
    parser.add_argument('--verbose', action='store_true', help='Enable verbose output with detailed information')
    parser.add_argument('--dumb', action='store_true', default=False, help='Try local patch application first. On failure, try smartapply, which may call a model.')
    return parser.parse_args()

def main():
    args = parse_arguments()
    import patchling.core as gd
    gd.VERBOSE = args.verbose
    if args.diff is not None:
        diff_text = args.diff
    else:
        diff_path = Path(args.diff_file)
        if not diff_path.exists():
            print(f"Error: Diff file '{args.diff_file}' does not exist.")
            return 1
        # LF-framed Git patches can carry literal CR bytes in hunk payloads.
        with diff_path.open(encoding="utf8", newline="") as stream:
            diff_text = stream.read()

    project_dir = args.project_dir

    if args.verbose:
        print("\n\033[1;34mDiff to be applied:\033[0m")
        print(color_code_diff(diff_text))
        print("")

    if args.dumb:
        with cli_diagnostics(args.verbose):
            success = apply_diff(project_dir, diff_text)
        if success:
            print("\033[1;32m✅ Diff applied successfully.\033[0m")
            return 0
        else:
            print("\033[1;31m❌ Failed to apply diff using git apply. Attempting smart apply.\033[0m")
            outcome = smart_apply_patch(project_dir, diff_text, "", args)
    else:
        outcome = smart_apply_patch(project_dir, diff_text, "", args)
    return 0 if outcome.ok else 1
        
if __name__ == "__main__":
    sys.exit(main())
