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
from functools import partial
from pathlib import Path
from patchling import _apply_options
from patchling._diagnostics import cli_diagnostics
from patchling.applydiff import LocalMatchError, _apply_local
from patchling.core import (
    _add_anchored_context_option, _add_local_first_option, _add_openai_option, _effort, _OPENAI_MODEL,
    smart_apply_patch, color_code_diff,
    _try_cli_match, SmartApplyError,
)

def parse_arguments():
    from . import DEFAULT_MODEL, __version__

    parser = argparse.ArgumentParser(
        allow_abbrev=False,
        description="Apply a reviewed patch. By default ordinary edits are sent to a model. Use --check or --local-only to stay offline."
    )
    parser.add_argument('--version', action='version', version=f'%(prog)s {__version__}')
    _add_openai_option(parser)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--resume", metavar="DIR", help="Revalidate and continue a private recovery checkpoint.")
    group.add_argument("--status", metavar="DIR", help="Read saved background job status as JSON offline.")
    group.add_argument("--reconnect", metavar="DIR",
                       help="Retrieve an accepted OpenAI proposal into its checkpoint without applying it.")
    parser.add_argument("--generation-timeout", type=float, metavar="SECONDS",
                        help="Limit the time spent retrieving a response with --reconnect.")
    packets = parser.add_mutually_exclusive_group()
    packets.add_argument("--export-pending", metavar="PATH",
                         help="Preview one unfinished path from --resume. Add --packet FILE to export it.")
    packets.add_argument("--stage-correction", metavar="PATCH",
                         help="Verify and stage a reviewed one-file diff against --packet. No project writes.")
    parser.add_argument("--packet", metavar="FILE", help="Private correction packet to write or verify.")
    parser.add_argument("--dependency", action="append", default=[], metavar="PATH",
                        help="Include one read-only dependency in --export-pending. Repeat as needed.")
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
        help=f"Model for applying the diff (default: $PATCHLING_SMARTAPPLY_MODEL or {DEFAULT_MODEL})."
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
    _add_local_first_option(mode)
    _add_anchored_context_option(parser)
    mode.add_argument('--check', action='store_true', help='Check the local match without writing or calling a model.')
    mode.add_argument('--local-only', action='store_true', help='Apply locally. Stop on a mismatch without calling a model.')
    parser.add_argument('--smart-match', action='store_true',
                        help='Use the local matcher from --local-first with --check or --local-only. '
                             'Can adapt names and relocate edits. Never requests a repair.')
    mode.add_argument('--dumb', action='store_true', help='Try local application first. An unmatched hunk can trigger model calls.')
    args = parser.parse_args()
    _apply_options.check_options(parser, args, generating=False)
    if args.smart_match and not (args.check or args.local_only):
        parser.error("--smart-match requires --check or --local-only.")
    if args.anchored_context and not (args.smart_match or args.local_first):
        parser.error("--anchored-context requires --smart-match or --local-first.")
    if not args.project_dir.strip():
        parser.error("Empty --project-dir. Use '.' for the current directory.")
    if args.applymodel is not None and not args.applymodel.strip():
        parser.error("--model needs a value.")
    if args.max_tokens is not None and args.max_tokens <= 0:
        parser.error("--max_tokens must be positive.")
    if args.openai and args.applymodel is None and not args.resume:
        args.applymodel = _OPENAI_MODEL
    return args

def main():
    return _apply_options.run(parse_arguments(), _run_cli)


def _run_cli(args, report=None):
    import patchling.core as gd
    gd.VERBOSE = args.verbose
    if args.status or args.reconnect:
        from ._jobs import command
        return command(args, report)
    if args.export_pending or args.stage_correction:
        from ._packets import command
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
        try:
            with cli_diagnostics(args.verbose):
                matcher = partial(_try_cli_match, anchored_context=args.anchored_context)
                changed = _apply_local(project_dir, diff_text, check=args.check,
                                       matcher=matcher if args.smart_match else None, anchored=args.anchored_context)
        except LocalMatchError as exc:
            if not args.dumb:
                print(f"Local check failed. {exc} No files written.")
                return 1
            print(f"{exc} Trying smart apply, which may call a model.")
        except (ValueError, SmartApplyError) as exc:
            print(f"Patch refused. {exc} No files written.")
            return 1
        except OSError as exc:
            print(f"Local application failed. {exc}")
            if not args.check:
                print("Inspect the project before retrying. Some files may have changed.")
            return 1
        else:
            if not changed:
                print("Patch matched. No changes needed.")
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
