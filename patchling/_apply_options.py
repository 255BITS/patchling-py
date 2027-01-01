"""Shared flags and CLI receipt handling. Diagnostics are opt in."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from contextlib import redirect_stdout
from pathlib import Path

from ._journal import Refusal, check_new, direct, publish
from ._validation import redact, working_directory
from .env import get_env


def _argv(raw):
    try:
        value = json.loads(raw)
    except ValueError:
        value = None
    if (not isinstance(value, list) or not value
            or not all(isinstance(arg, str) and "\x00" not in arg for arg in value)
            or not value[0].strip()):
        raise argparse.ArgumentTypeError("expected a JSON array of strings starting with an executable")
    return value


def add_options(parser, *, generating):
    parser.add_argument("--diagnostics", action="store_true",
                        help="Print a v2 JSON receipt with per-hunk decisions and hashes.")
    parser.add_argument("--diagnostic-excerpts", metavar="FILE",
                        help="Also save bounded mismatch excerpts to a new private file. Implies --diagnostics.")
    parser.add_argument("--recovery-dir", metavar="DIR",
                        help="Keep a private checkpoint in a new directory. Match locally and stage unresolved files.")
    parser.add_argument("--repair-pending", action="store_true",
                        help="Explicitly allow paid repair of eligible pending windows in recovery mode.")
    parser.add_argument("--validate", type=_argv, metavar="JSON_ARGV",
                        help="After a complete apply, run this trusted JSON argument vector once without a shell.")
    parser.add_argument("--validation-cwd", metavar="DIR", help="Validator directory inside the project (default root).")
    parser.add_argument("--validation-timeout", type=float, metavar="SECONDS", help="Validator timeout (default 60).")
    parser.add_argument("--validation-output-limit", type=int, metavar="BYTES",
                        help="Validator output retained (default 4096 bytes, maximum 65536).")
    if generating:
        parser.add_argument("--corrections", type=int, choices=(0, 1), default=0,
                            help="Allow one paid corrective generation after a nonzero validator exit (default 0).")
        parser.set_defaults(resume=None, check=False, local_only=False)
    else:
        parser.add_argument("--apply-json", action="store_true", help="Print a v1 JSON receipt on stdout.")
        parser.set_defaults(corrections=0)


def _checkpoint_command(parser, args):
    """--status and --reconnect stand alone. Refuse any option that could apply, repair or validate."""
    paths = [path for path in (args.status, args.reconnect) if path is not None]
    if args.generation_timeout is not None and (args.reconnect is None
                                                or not 0 < args.generation_timeout < math.inf):
        parser.error("--generation-timeout requires --reconnect and a finite positive number of seconds.")
    if not paths:
        return False
    if not paths[0].strip():
        parser.error("Expected a nonempty path.")
    allowed = {"status", "reconnect", "generation_timeout", "project_dir", "diagnostics", "apply_json", "beep"}
    if any(value != parser.get_default(name) for name, value in vars(args).items() if name not in allowed):
        parser.error("--status and --reconnect only accept --project-dir, --diagnostics and, for --reconnect, "
                     "--generation-timeout. Apply the proposal later with --resume.")
    args.diagnostics = args.apply_json = True
    return True


def check_options(parser, args, *, generating):
    if not generating and _checkpoint_command(parser, args):
        return
    if any(s is not None and not s.strip() for s in (
            args.diagnostic_excerpts, args.recovery_dir, args.resume, args.validation_cwd)):
        parser.error("Expected a nonempty path.")
    _check_merge_mode(parser, args)
    if args.resume and args.recovery_dir:
        parser.error("--resume and --recovery-dir are mutually exclusive.")
    if args.check and (args.diagnostic_excerpts or args.recovery_dir or args.validate):
        parser.error("--check is read-only. Use --diagnostics to inspect a match.")
    if args.repair_pending and (args.check or args.local_only or not (args.recovery_dir or args.resume)):
        parser.error("--repair-pending needs --resume or --recovery-dir and cannot run offline.")
    if args.resume and not (args.check or args.local_only or args.repair_pending):
        parser.error("--resume requires --check, --local-only or --repair-pending.")
    if not generating and args.dumb and (args.resume or args.recovery_dir or args.diagnostics
                                        or args.diagnostic_excerpts or args.apply_json or args.validate):
        parser.error("Use --repair instead of --dumb with reporting, recovery or validation.")
    if args.recovery_dir or args.resume:
        if args.local_only or args.check:
            args.smart_match = True
        args.anchored_context = True
    if args.diagnostic_excerpts:
        args.diagnostics = True
    if args.diagnostics:
        args.apply_json = True
    if generating and not args.apply and (args.recovery_dir or args.validate or args.diagnostics):
        parser.error("Diagnostics, recovery and validation require --apply.")
    if not args.validate and (args.corrections or any(x is not None for x in (
            args.validation_cwd, args.validation_timeout, args.validation_output_limit))):
        parser.error("Validation options and --corrections require --validate.")
    if args.validation_timeout is not None and not 0 < args.validation_timeout < math.inf:
        parser.error("--validation-timeout must be finite and positive.")
    if args.validation_output_limit is not None and not 0 < args.validation_output_limit <= 65536:
        parser.error("--validation-output-limit must be between 1 and 65536.")
    args._unused_repair = _unused_repair(args, generating)
    args.validation_cwd = args.validation_cwd or "."
    args.validation_timeout = args.validation_timeout or 60
    args.validation_output_limit = args.validation_output_limit or 4096


def _check_merge_mode(parser, args):
    """Allow one answer to whether, and when, a model may merge an edit."""
    if args.repair:
        for name in ("check", "local_only", "model_first", "dumb"):
            if getattr(args, name, False):
                parser.error(f"--repair cannot be combined with --{name.replace('_', '-')}.")
    if args.recovery_dir or args.resume:
        if args.repair:
            parser.error("--repair does not work with --recovery-dir or --resume. "
                         "Use --repair-pending to allow paid repairs there.")
        if args.model_first:
            parser.error("--model-first does not work with --recovery-dir or --resume. They always match locally first.")
    args.local_first = args.local_first or args.repair
    # An unmatched --dumb patch goes to the model whole.
    args.model_first = args.model_first or getattr(args, "dumb", False)


def _unused_repair(args, generating):
    """Name the repair settings that the default merge, which has no repairs, will not use."""
    if (args.check or args.local_only or args.local_first or args.model_first or args.recovery_dir or args.resume
            or generating and not args.apply):
        return []
    settings = {"--applymodel" if generating else "--model": args.applymodel,
                "--apply-reasoning-effort" if generating else "--reasoning-effort": args.apply_reasoning_effort}
    if not generating:
        settings.update({"--max_tokens": args.max_tokens, "--openai": args.openai, "--anthropic": args.anthropic})
    if not (args.applymodel or args.openai or args.anthropic):
        settings["PATCHLING_SMARTAPPLY_MODEL"] = (get_env("PATCHLING_SMARTAPPLY_MODEL") or "").strip()
    return [name for name, value in settings.items() if value]


def _preflight(args):
    if getattr(args, "recovery_dir", None):
        check_new(args.recovery_dir)
    if getattr(args, "validate", None):
        working_directory(getattr(args, "project_dir", "."), args.validation_cwd)
    if getattr(args, "diagnostic_excerpts", None):
        path = direct(args.diagnostic_excerpts)
        if os.path.lexists(path) or not path.parent.is_dir():
            raise Refusal("excerpts_unavailable")
    outputs = [Path(value).resolve() for key in ("diagnostic_excerpts", "recovery_dir", "save_diff",
                                                  "filter_cache", "filter_decisions")
               if (value := getattr(args, key, None))]
    if len(set(outputs)) != len(outputs):
        raise Refusal("conflicting_outputs")


def _excerpt(decision):
    start = max(0, decision.record["column"] - 33)
    result = decision.record.copy()
    for key, row in decision.mismatch_rows.items():
        result[key] = row[start:start + 96] if redact(row) == row else "[redacted]"
    return result


def run(args, execute):
    """Redirect *all* human CLI output, including errors, when printing JSON."""
    diagnostic = getattr(args, "diagnostics", False)
    machine = getattr(args, "apply_json", False)
    report = dict(version=2 if diagnostic else 1, ok=False, filter=None, generation=None, repair=None, apply=None)
    if machine:
        args.beep = False
    if diagnostic:
        args._trace = []
        report.update(hunks=[], errors=[])
    try:
        with redirect_stdout(sys.stderr if machine else sys.stdout):
            _preflight(args)
            if unused := getattr(args, "_unused_repair", None):
                verb = "applies" if len(unused) == 1 else "apply"
                print(f"{' and '.join(unused)} only {verb} to model repairs, which are off. "
                      "Use --repair to allow them.")
            status = execute(args, report if machine or getattr(args, "recovery_dir", None)
                             or getattr(args, "resume", None) or getattr(args, "validate", None) else None)
            if diagnostic and args.diagnostic_excerpts:
                items = [_excerpt(d) for d in args._trace if d.mismatch_rows]
                publish(direct(args.diagnostic_excerpts), json.dumps({"version": 1, "hunks": items}).encode())
            return status
    except (Refusal, OSError) as exc:
        reason = str(exc) if isinstance(exc, Refusal) else "filesystem_error"
        report["ok"] = False
        if diagnostic:
            report["errors"].append(dict(reason=reason))
        print(f"Patchling stopped ({reason}).", file=sys.stderr)
        return 1
    finally:
        if diagnostic:
            report["hunks"] = [d.record for d in args._trace]
        if machine:
            print(json.dumps(report))
