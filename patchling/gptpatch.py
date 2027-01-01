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
from patchling import _apply_options
from patchling._diagnostics import cli_diagnostics
from patchling.applydiff import LocalMatchError, _apply_local
from patchling.core import (
    _add_anchored_context_option, _add_merge_options, _add_provider_options, _check_claude_options,
    _claude, _effort, _OPENAI_MODEL,
    smart_apply_patch, color_code_diff,
    _try_cli_match, SmartApplyError,
)

def parse_arguments():
    from . import DEFAULT_MODEL, __version__

    parser = argparse.ArgumentParser(
        allow_abbrev=False,
        description="Apply a reviewed patch without calling a model. One edit that does not fit stops the whole patch. "
                    "Use --repair to let a model fix it."
    )
    parser.add_argument('--version', action='version', version=f'%(prog)s {__version__}')
    _add_provider_options(parser)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--resume", metavar="DIR", help="Revalidate and continue a private recovery checkpoint.")
    group.add_argument("--status", metavar="DIR",
                       help="Print the saved state of an OpenAI background proposal as JSON. Sends nothing.")
    group.add_argument("--reconnect", metavar="DIR",
                       help="Read an accepted OpenAI background proposal into its checkpoint. Never submits another "
                            "one and never changes project files.")
    parser.add_argument("--generation-timeout", type=float, metavar="SECONDS",
                        help="Longest wait with --reconnect (default 30 minutes plus the completion window).")
    _apply_options.add_options(parser, generating=False)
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
        help="Model for --repair, --model-first, --dumb and --repair-pending "
             f"(default: $PATCHLING_SMARTAPPLY_MODEL or {DEFAULT_MODEL})."
    )
    parser.add_argument(
        "--max_tokens",
        type=int,
        default=None,
        help="Maximum tokens for the LLM response. When omitted, smartapply sizes the budget to the input so parallel applies do not reserve a flat 30000-token balance."
    )
    parser.add_argument('--reasoning-effort', type=_effort, dest='apply_reasoning_effort',
                        help='Reasoning effort for model-assisted patching, e.g. none.')
    parser.add_argument('--verbose', action='store_true', help='Enable verbose output with detailed information')
    mode = parser.add_mutually_exclusive_group()
    _add_merge_options(parser, mode)
    _add_anchored_context_option(parser)
    mode.add_argument('--check', action='store_true', help='Check the local match without writing or calling a model.')
    mode.add_argument('--local-only', action='store_true', help='Apply locally. Stop on a mismatch without calling a model.')
    parser.add_argument('--smart-match', action='store_true',
                        help='Use the default matcher with --check or --local-only, which otherwise need the declared '
                             'line positions. Can adapt names and relocate edits. Takes the nearest of several '
                             'equal places. Never requests a repair.')
    mode.add_argument('--dumb', action='store_true', help='Try local application first. An unmatched hunk can trigger model calls.')
    args = parser.parse_args()
    _apply_options.check_options(parser, args, generating=False)
    if args.smart_match and not (args.check or args.local_only):
        parser.error("--smart-match requires --check or --local-only. Without a mode, "
                     "patchling-apply already uses this matcher.")
    if args.anchored_context and (args.model_first or (args.check or args.local_only) and not args.smart_match):
        parser.error("--anchored-context requires local smart matching. Add --smart-match to --check or --local-only. "
                     "Leave out --model-first and --dumb.")
    if not args.project_dir.strip():
        parser.error("Empty --project-dir. Use '.' for the current directory.")
    if args.applymodel is not None and not args.applymodel.strip():
        parser.error("--model needs a value.")
    if args.max_tokens is not None and args.max_tokens <= 0:
        parser.error("--max_tokens must be positive.")
    if args.openai and args.applymodel is None and not args.resume:
        args.applymodel = _OPENAI_MODEL
    if args.anthropic:
        _check_claude_options(parser, args, generating=False)
        if args.applymodel is None and not args.resume:
            args.applymodel = _claude.MODEL
    return args

def main():
    return _apply_options.run(parse_arguments(), _run_cli)


def _run_cli(args, report=None):
    import patchling.core as gd
    gd.VERBOSE = args.verbose
    if args.status is not None or args.reconnect is not None:
        from ._jobs import command
        return command(args, report)
    if args.resume:
        diff_text = None
    elif args.diff is not None:
        diff_text = args.diff
    else:
        diff_path = Path(args.diff_file)
        try:
            # LF-framed Git patches can carry literal CR bytes in hunk payloads.
            diff_text = diff_path.read_bytes().decode("utf-8")
        except (OSError, UnicodeError) as exc:
            print(f"Cannot read UTF-8 patch {diff_path}: {exc}")
            return 1

    project_dir = Path(args.project_dir)
    if not project_dir.is_dir():
        print(f"Project directory does not exist or is not a directory: {project_dir}")
        return 1

    if args.verbose and diff_text is not None:
        print("\n\033[1;34mDiff to be applied:\033[0m")
        print(color_code_diff(diff_text))
        print("")

    if report is not None or args.recovery_dir or args.resume or args.validate:
        from ._application import apply_proposal
        return apply_proposal(project_dir, diff_text, args, report)

    if args.check or args.local_only or args.dumb:
        from ._application import NO_CHANGES, already_applied, check_failure, explained, number_notes
        notes = []

        def matcher(path, source, patch):
            match = _try_cli_match(path, source, patch, anchored_context=args.anchored_context, nearest=True)
            if match and match[0] == "clean":
                notes.extend(number_notes(path, source, patch))
            return match

        try:
            with cli_diagnostics(args.verbose):
                changed = _apply_local(project_dir, diff_text, check=args.check,
                                       matcher=matcher if args.smart_match else None, anchored=args.anchored_context)
        except LocalMatchError as exc:
            if not args.dumb:
                print(check_failure(project_dir, diff_text, args, exc))
                return 1
            print(f"{exc} Trying smart apply, which may call a model.")
        except (ValueError, SmartApplyError) as exc:
            applied = " The patch is already applied." if args.check and already_applied(project_dir, diff_text) else ""
            print(f"Patch refused. {explained(exc)}{applied} No files written.")
            return 1
        except OSError as exc:
            print(f"Local application failed. {exc}")
            if not args.check:
                print("Inspect the project before retrying. Some files may have changed.")
            return 1
        else:
            for note in notes:
                print(note)
            if not changed:
                applied = args.check and already_applied(project_dir, diff_text)
                print(NO_CHANGES if applied else "Patch matched. No changes needed.")
            elif args.check:
                print("Patch matches locally. No files written.")
            else:
                print("Patch applied locally.")
            return 0
    outcome = smart_apply_patch(project_dir, diff_text, "", args)
    if args.beep:
        print("\a")
    return 0 if outcome.ok else 1

if __name__ == "__main__":
    sys.exit(main())
