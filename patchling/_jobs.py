"""Recover an accepted OpenAI author request without starting another one."""

from __future__ import annotations

import hashlib
import json
import os
import time
from contextlib import contextmanager
from datetime import datetime, timezone

import httpx

from . import _background, _recovery, core
from ._completion import IncompleteCompletionError
from ._diagnostics import cli_diagnostics
from ._hunks import digest
from ._journal import Journal, Refusal


def _entry(journal):
    return journal.data["correction" if journal.data["rounds"] else "author"]


@contextmanager
def _record_failure(journal):
    try:
        yield
    except _background.UnavailableResponseError as exc:
        journal.finish_background(exc.reason)
        journal.save()
        raise
    except IncompleteCompletionError as exc:
        prompt, completion, total = exc.token_usage
        entry = _entry(journal)
        entry.update(status="failed", prompt_tokens=prompt, completion_tokens=completion, total_tokens=total)
        if exc.prompt_cache:
            entry["prompt_tokens_details"] = exc.prompt_cache
        journal.finish_background("failed")
        journal.save()
        raise


class BackgroundCheckpoint:
    """Persist only the fingerprint and input digests, never the request body."""

    def __init__(self, journal, args, inputs, filtering):
        self.journal = journal
        self.inputs = inputs
        self.filtering = filtering
        _recovery._repair_settings(journal, args, generating=True)

    def generate(self, **kwargs):
        with _record_failure(self.journal):
            return _background.generate(checkpoint=self, **kwargs)

    def dispatch(self, body, window):
        state = self.journal.data
        correction = bool(state["rounds"])
        if correction:
            inputs = {path: item["applied_sha256"] for path, item in state["rounds"][-1]["files"].items()
                      if item["applied_sha256"] is not None}
        else:
            inputs = {path: digest(content) for path, content in self.inputs.items()}
        encoded = json.dumps(body, separators=(",", ":"), sort_keys=True).encode()
        # A crash during the POST must never be mistaken for permission to retry it.
        state["background"] = dict(
            phase="correction" if correction else "generation", status="submission_uncertain",
            started_at=datetime.now(timezone.utc).isoformat(), model=body["model"],
            request_sha256=hashlib.sha256(encoded).hexdigest(), completion_window=window,
            inputs=inputs, filter=None if correction else self.filtering,
        )
        self.journal.save()

    def accept(self, response_id):
        self.journal.data["background"].update(status="accepted", response_id=response_id)
        self.journal.save()


def describe(journal):
    """Allowlist public fields. Never serialize a private checkpoint as status."""
    job = journal.data.get("background")
    if not job:
        raise Refusal("no_background_job")
    info = {k: job[k] for k in ("phase", "status", "started_at", "model", "request_sha256", "completion_window")}
    info["can_reconnect"] = job["status"] == "accepted"
    if job["status"] == "completed":
        state = journal.data["rounds"][int(job["phase"] == "correction")]
        info["proposal_sha256"] = state["proposal_sha256"]
        if "preflight_error" in state:
            info["preflight_error"] = state["preflight_error"]
    return info


def _retrieve(journal, job, timeout):
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not key:
        raise Refusal("missing_openai_key")
    start = time.monotonic()
    cache = {}
    try:
        with _record_failure(journal):
            result = _background.retrieve(api_key=key, response_id=job["response_id"],
                                          timeout=timeout, completion_window=job["completion_window"])
            with cli_diagnostics(False) as log:
                _, diff, prompt, completion, total = core._parse_diff_response(result, start, None, log, cache)
    except _background.PendingResponseError as exc:
        raise Refusal("background_pending") from exc
    except _background.UnavailableResponseError as exc:
        raise Refusal("background_" + exc.reason) from exc
    except IncompleteCompletionError as exc:
        raise Refusal("background_failed") from exc
    except Refusal:
        raise
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        raise Refusal("retrieval_failed") from exc
    generation = dict(model=job["model"], prompt_tokens=prompt, completion_tokens=completion, total_tokens=total)
    if cache:
        generation["prompt_tokens_details"] = cache
    entry = _entry(journal)
    entry.update(generation, status="received")
    return diff, generation


def _reconnect(journal, args, report):
    status = describe(journal)
    if status["status"] == "completed":
        if "preflight_error" in status:
            raise Refusal(status["preflight_error"])
        return
    if not status["can_reconnect"]:
        print("No retrievable response. Check provider history before explicitly starting a new paid generation.")
        raise Refusal("background_" + status["status"])
    job = journal.data["background"]
    diff, generation = _retrieve(journal, job, args.generation_timeout)
    report[job["phase"]] = generation
    try:
        if job["phase"] == "correction":
            _recovery.check_correction(diff, journal.proposal(0), job["inputs"])
        elif not diff.strip():
            raise Refusal("empty_proposal")
    except Refusal as exc:
        _entry(journal).update(status="failed", reason=str(exc))
        journal.finish_background("failed")
        journal.save()
        raise
    # Reuse the original generation's preflight. Only a later, independent
    # --resume may install the retrieved proposal or run a validator.
    _recovery.prepare(journal, args, diff=diff, generation=generation, filtering=job["filter"],
                      original_hashes=job["inputs"])
    print("Proposal saved privately. Review it before resuming offline.")


def command(args, report):
    directory = args.status or args.reconnect
    readonly = bool(args.status)
    journal = Journal(directory, args.project_dir, resume=True, check=readonly)
    with journal.open(status=readonly):
        report["background"] = describe(journal)
        try:
            if not readonly:
                _reconnect(journal, args, report)
        finally:
            report["background"] = describe(journal)
            report["recovery"] = journal.usage()
        report["ok"] = True
        return 0
