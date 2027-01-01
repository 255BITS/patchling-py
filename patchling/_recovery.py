"""Resumable application of a saved, immutable proposal. No generation here."""

from __future__ import annotations

import os
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import core
from ._hunks import digest, match_edit_block, plan_section
from ._journal import Refusal, _sync, direct
from .applydiff import (
    PatchError,
    UnsafePathError,
    _apply_unified,
    _check_file_operation,
    _disk_targets,
    _file_operation,
    _patch_groups,
    _ProjectFiles,
)
from .editblocks import is_parsed_edit_block
from .repair_window import pending_window, verify_pending


def read_target(root, path):
    try:
        target = _disk_targets(root, [path])[path]
        direct(target)
        return target.read_bytes().decode()
    except FileNotFoundError:
        return None
    except (PatchError, UnsafePathError, RuntimeError, UnicodeError) as exc:
        raise Refusal("unsafe_target") from exc


def _write(root, path, before, after):
    """Publish one entire file. Retain the existing mode and refuse a stale base."""
    target = root / path
    if before is None:
        direct(target.parent).mkdir(parents=True, exist_ok=True)
    direct(target)
    if after is None:
        if read_target(root, path) != before:
            raise Refusal("stale_write")
        target.unlink()
    else:
        fd, name = tempfile.mkstemp(prefix=".patchling-", dir=target.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(after.encode())
                stream.flush()
                if before is not None and hasattr(os, "fchmod"):
                    os.fchmod(fd, stat.S_IMODE(target.stat().st_mode) & 0o777)
                os.fsync(fd)
            if read_target(root, path) != before:
                raise Refusal("stale_write")
            if before is None:
                os.link(name, target)
            else:
                os.replace(name, target)
        finally:
            Path(name).unlink(missing_ok=True)
    _sync(target.parent)


def _rows(text):
    # Split physical rows only. A Unicode line separator can be literal data.
    from .applydiff import _LINE_BREAK
    start = 0
    for end in _LINE_BREAK.finditer(text):
        yield text[start:end.end()]
        start = end.end()
    if start < len(text):
        yield text[start:]


def _resolved_change(before, current, plan, previous):
    """Allow manual resolution only inside previously pending, localized hunks.

    Verify the bytes between the old and new ranges. This also lets an
    already-satisfied insertion change the offsets of later staged edits.
    """
    if before is None or current is None or not previous or len(plan.decisions) != len(previous):
        return False
    old, new = list(_rows(before)), list(_rows(current))
    a = b = 0
    for d, prev in zip(plan.decisions, previous, strict=True):
        if (prev["status"] != "pending" or len(prev["candidates"]) != 1
                or not d.ready or d.record["method"] not in ("exact", "postimage")):
            continue
        start, length = prev["candidates"][0]
        start -= 1
        if (prev["sha256"] != d.record["sha256"] or start < a or d.start < b
                or old[a:start] != new[b:d.start]):
            return False
        a, b = start + length, d.end
    return old[a:] == new[b:]


def _manual_resolution(path, sections, previous, original, current):
    """Compare the first unfinished section on the same basis as its original plan."""
    for i, patch in enumerate(sections, 1):
        records = [row for row in previous if row["section"] == i]
        if not records or original is None or current is None:
            return False
        if any(row["status"] == "pending" for row in records):
            plan = plan_section(current, patch, path, i)
            return _resolved_change(original, current, plan, records)
        if (_file_operation(patch) or any(row["status"] != "matched" or row["method"] != "exact"
                                          for row in records)):
            return False
        before_plan = plan_section(original, patch, path, i)
        after_plan = plan_section(current, patch, path, i)
        if not before_plan.complete or not after_plan.complete:
            return False
        if any(d.record["method"] != "exact" for d in after_plan.decisions):
            return False
        original, current = before_plan.replay(), after_plan.replay()
    return False


@dataclass
class _Work:
    path: str
    sections: list
    before: str | None
    state: dict
    after: str | None = None
    done: bool = False

    def prepare(self, journal):
        item = self.state
        live = digest(self.before)
        if item["status"] == "applied":
            if live != item["applied_sha256"]:
                raise Refusal("stale_resume")
            self.done = True
        elif item["status"] == "ready" and live == item["staged_sha256"]:
            # A crash between rename and the applied checkpoint.
            item.update(status="applied", applied_sha256=live)
            self.done = True
        elif live != item["source_sha256"]:
            if item["status"] != "pending" or self.before is None:
                raise Refusal("stale_resume")
            if not _manual_resolution(self.path, self.sections, item["hunks"],
                                      journal.blob(item["source_sha256"]), self.before):
                raise Refusal("stale_resume")
            item["source_sha256"] = journal.snapshot(self.before)

    def plan(self, journal, args, meter, batch, trace):
        content = self.before
        blocked = False
        records = []
        for i, patch in enumerate(self.sections, 1):
            if is_parsed_edit_block(patch):
                decision, output = match_edit_block(self.path, content, patch)
                decision.record["round"] = len(journal.data["rounds"])
                records.append(decision.record)
                trace.append(decision)
                blocked = output is None
                if not blocked:
                    content = output
                continue
            operation = _file_operation(patch)
            section = plan_section(content or "", patch, self.path, i, blocked=blocked)
            for d in section.decisions:
                d.record["round"] = len(journal.data["rounds"])
            records.extend(d.record for d in section.decisions)
            trace.extend(section.decisions)
            if blocked:
                continue
            if operation:
                try:
                    complete = _check_file_operation(content, patch, exact_positions=True)
                    if complete is not None:
                        _, content = complete
                    else:
                        content = _apply_unified("", patch, exact_positions=True)
                        if content is None:
                            raise PatchError("Invalid creation")
                except PatchError:
                    blocked = True
                for d in section.decisions:
                    if blocked:
                        d.refuse("file_operation_conflict")
                    else:
                        d.record.update(status="matched", method=operation, reason=None)
                continue
            if content is None:
                for d in section.decisions:
                    d.refuse("missing_file")
                blocked = True
                continue
            if not section.complete:
                if section.can_retry_context():
                    # Do not lose the existing identifier and anchored edge
                    # strategies when the caller enables checkpointing.
                    try:
                        local = core._try_cli_match(self.path, content, patch, anchored_context=True, plan=section)
                    except core.SmartApplyError:
                        # Its added lines may already be there. A repair would add them again.
                        local = None
                        for d in section.decisions:
                            if not d.ready:
                                d.refuse("ambiguous_match")
                    if local is not None:
                        method, content = local
                        section.matched(method)
                        continue
                _repair_pending(journal, args, meter, batch, section)
            assembled = section.replay()
            if section.complete and any(d.record["method"] == "repair" for d in section.decisions):
                # Check the entire splice against the author's +/- rows as well
                # as each reply's neighborhood. Satisfied edits consume no rows.
                intent = "\n".join(d.raw for d in section.decisions if d.record["status"] != "satisfied")
                try:
                    core._validated_rewrite(self.path, content, intent, assembled, cli=True)
                except core._RejectedRepair as exc:
                    for d in section.decisions:
                        if d.record["method"] == "repair":
                            d.record["repair"] = dict(status="rejected", reason=exc.reason)
                            d.refuse("assembly_mismatch")
                    assembled = section.replay()
            content = assembled
            blocked = not section.complete
        self.after = content
        self.state.update(status="pending" if blocked else "ready", hunks=records,
                          staged_sha256=journal.snapshot(content))


def _repair_pending(journal, args, meter, batch, section):
    """Never broaden an unresolved hunk to a whole-file repair."""
    if section.unsafe:
        return
    for d in section.decisions:
        if d.record["reason"] != "context_mismatch":
            continue
        window = pending_window(section, d)
        if window is None:
            continue
        region, win = window
        identity = dict(round=len(journal.data["rounds"]), path=d.record["path"],
                        section=d.record["section"], hunk=d.record["hunk"],
                        proposal_sha256=d.record["sha256"], region_sha256=digest(region))
        prior = next((r for r in journal.data["requests"] if r["id"] == identity), None)
        if prior is not None:
            if prior["status"] == "accepted":
                # A validated reply can only keep every retained byte and
                # supply the exact additions. Rebuild it without a second call.
                verify_pending(section, d, win, reuse=True)
            d.record["repair"] = dict(status=prior["status"], reason=prior.get("reason"))
            continue
        if not args.repair_pending or batch.reason:
            continue
        key, url = core._cli_provider(args, repair=True)
        if not (key or "").strip() or args.anthropic and not core._claude.installed():
            d.record["repair"] = dict(status="skipped", reason="missing_provider_key")
            continue
        model = args.applymodel or core.get_env("PATCHLING_SMARTAPPLY_MODEL") or core.DEFAULT_MODEL
        usage = core._RepairMeter()
        request = dict(id=identity, status="in_flight", usage=usage.summary)
        journal.data["requests"].append(request)
        usage.start(model)
        meter.start(model)
        journal.save()
        try:
            response = core.call_llm_for_apply_with_think_tool_available(
                d.record["path"], region, win.patch, model, api_key=key, base_url=url,
                max_tokens=args.max_tokens, reasoning_effort=args.apply_reasoning_effort,
                preserve_whitespace=True, windowed=True, _meter=_ReplyMeter(usage, meter),
            )
            verify_pending(section, d, win, response)
            request.update(status="accepted")
        except (core._RejectedRepair, core.IncompleteCompletionError) as exc:
            request.update(status="rejected", reason=core._reply_problem(exc))
        except Exception as exc:
            batch.failed(exc)
            request.update(status="unknown", reason="provider_error")
        d.record["repair"] = dict(status=request["status"], reason=request.get("reason"))
        journal.save()


class _ReplyMeter:
    """Count before dispatch, even if the process dies before receiving usage."""

    def __init__(self, *meters):
        self.meters = meters

    def start(self, model):
        pass  # Already durable before entering the transport.

    def record(self, response):
        for meter in self.meters:
            meter.record(response)


def check_correction(proposal, previous, files):
    """Refuse a correction that repeats the first proposal or leaves the files it was given."""
    if not proposal.strip() or proposal.strip() == previous.strip():
        raise Refusal("repeated_or_empty_correction")
    try:
        groups = _patch_groups(proposal, anchored=True, files=files)
    except ValueError as exc:
        raise Refusal("invalid_correction") from exc
    if not groups or any(path not in files for path, _ in groups):
        raise Refusal("correction_out_of_scope")


def _prepare(journal, state, diff, original_files, original_hashes, *, fresh):
    groups = _patch_groups(diff, anchored=True, files=_ProjectFiles(journal.root))
    if not groups:
        raise Refusal("empty_patch")
    paths = [path for path, _ in groups]
    journal.reserve(paths)
    hashed = original_hashes is not None
    originals = original_hashes if hashed else original_files
    _disk_targets(journal.root, paths, original_files=originals)
    entries = state["files"]
    # A corrective diff can touch just a subset of the first pass. The
    # other completed files are still part of the validated project.
    for earlier in journal.data["rounds"][:-1]:
        for path, item in earlier["files"].items():
            if path not in paths and (item["status"] != "applied"
                                      or digest(read_target(journal.root, path)) != item["applied_sha256"]):
                raise Refusal("stale_resume")
    if not fresh and set(entries) != set(paths):
        raise Refusal("invalid_manifest")
    work = []
    for path, sections in groups:
        before = read_target(journal.root, path)
        if originals is not None and (digest(before) if hashed else before) != originals.get(path):
            raise Refusal("stale_write")
        if fresh:
            sha = journal.snapshot(before)
            entries[path] = dict(status="unstarted", initial_sha256=sha, source_sha256=sha, hunks=[])
        item = _Work(path, sections, before, entries[path])
        item.prepare(journal)
        work.append(item)
    return work


def _repair_settings(journal, args, *, generating):
    """Pin the selected provider without persisting its URL or credentials."""
    settings = journal.data.get("repair_settings")
    if settings and args.repair_pending:
        # Checkpoints from before --anthropic do not record it.
        saved = dict(openai=settings["openai"], anthropic=settings.get("anthropic", False))
        if any(getattr(args, name) and not used for name, used in saved.items()):
            raise Refusal("repair_provider_changed")
        args.openai, args.anthropic = saved["openai"], saved["anthropic"]
        if digest(core._cli_provider(args, repair=True)[1]) != settings["url_sha256"]:
            raise Refusal("repair_provider_changed")
        args.applymodel = args.applymodel or settings["model"]
        args.apply_reasoning_effort = args.apply_reasoning_effort or settings["effort"]
        args.max_tokens = args.max_tokens or settings["max_tokens"]
    if not settings and (generating or args.repair_pending or args.openai or args.anthropic
                         or args.applymodel):
        if not args.applymodel:
            args.applymodel = (core._OPENAI_MODEL if args.openai else
                               core._claude.MODEL if args.anthropic else None)
        model = args.applymodel or core.get_env("PATCHLING_SMARTAPPLY_MODEL") or core.DEFAULT_MODEL
        journal.data["repair_settings"] = dict(
            openai=args.openai, anthropic=args.anthropic, model=model,
            effort=args.apply_reasoning_effort, max_tokens=args.max_tokens,
            url_sha256=digest(core._cli_provider(args, repair=True)[1]),
        )


def prepare(journal, args, *, diff=None, original_files=None, generation=None, filtering=None,
            original_hashes=None):
    """Bind each target to its input bytes before any publication or paid repair.

    `original_hashes` takes the place of `original_files` when only the SHA-256 of each input was kept.
    Without `diff` they finish the interrupted check of a proposal that is already in the checkpoint.
    """
    fresh = diff is not None or original_hashes is not None
    if diff is None:
        state = journal.data["rounds"][-1]
        if "preflight_error" in state and not (original_hashes is not None and journal.can_reconnect()):
            raise Refusal(state["preflight_error"])
        diff = journal.proposal(len(journal.data["rounds"]) - 1)
    else:
        state = journal.add_round(diff, generation, filtering)
        if generation:
            # Bind the paid reply and usage before touching the project. An
            # interrupted snapshot must never be rebuilt from a changed tree.
            state["preflight_error"] = "preflight_interrupted"
            journal.save()
    try:
        work = _prepare(journal, state, diff, original_files, original_hashes, fresh=fresh)
        if not args.check and (fresh or args.repair_pending and any(not item.done for item in work)):
            _repair_settings(journal, args, generating=generation is not None)
    except (Refusal, PatchError, UnsafePathError, OSError, RuntimeError, UnicodeError) as exc:
        reason = str(exc) if isinstance(exc, Refusal) else "unsafe_target"
        if isinstance(exc, OSError) and "background" in journal.data:
            # For example a full disk. A reconnect has the input hashes and can try again.
            reason = "preflight_interrupted"
        if fresh:
            state["preflight_error"] = reason
            journal.save()
        raise Refusal(reason) from exc
    state.pop("preflight_error", None)
    journal.save()
    return work


def apply(journal, args, meter, trace, work):
    """Plan every file against the prepared inputs, then publish complete files."""
    batch = core._RepairBatch()
    failures = {}
    rejected = []
    for item in work:
        if item.done:
            continue
        item.plan(journal, args, meter, batch, trace)
        if item.state["status"] == "pending":
            failures[item.path] = "unresolved_hunks"
            if any(d.get("repair", {}).get("status") == "rejected" for d in item.state["hunks"]):
                rejected.append(item.path)
        journal.save()

    # Provider calls can outlive an external change to the proposal or a
    # snapshot. Recheck every referenced byte before the first publication.
    if not args.check:
        journal.verify_inputs()
    for item in work:
        if read_target(journal.root, item.path) != item.before:
            raise Refusal("stale_write")
    # As in --local-only, no write can precede a later file's refusal.
    preflight = args.check or (args.local_only and bool(failures))
    changed, skipped = [], []
    for item in work:
        if item.path in failures:
            print(f"{item.path}: unresolved hunks. The live file was left unchanged.")
            continue
        if item.done or preflight:
            skipped.append(item.path)
            continue
        try:
            journal.verify()
            if item.before != item.after:
                _write(journal.root, item.path, item.before, item.after)
                changed.append(item.path)
                print(f"Updated {item.path}.")
            else:
                skipped.append(item.path)
            item.state.update(status="applied", applied_sha256=digest(item.after))
            journal.save()
        except (OSError, ValueError) as exc:
            failures[item.path] = str(exc) if isinstance(exc, Refusal) else "write_failed"
            break
    return core.SmartApplyResult(tuple(sorted(changed)), tuple(sorted(skipped)), failures,
                                 rejected_repairs=tuple(sorted(rejected)))
