"""Keep the ID of an accepted OpenAI proposal in a checkpoint, and read that proposal again later.

Only `BackgroundCheckpoint.generate` can submit. The commands below send GET requests or nothing.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import time
from contextlib import contextmanager
from datetime import datetime, timezone

from . import _background, _recovery, core
from ._completion import IncompleteCompletionError
from ._diagnostics import cli_diagnostics
from ._hunks import digest
from ._journal import Journal, Refusal


def _entry(journal):
    """The usage record of the generation that is still without a proposal."""
    return journal.data["correction" if journal.data["rounds"] else "author"]


@contextmanager
def _final_failures(journal):
    """Record an answer that will not change. Keep the ID after every other error."""
    try:
        yield
    except _background.BackgroundError as exc:
        status = {"submission_rejected": "failed", "background_expired": "expired"}.get(exc.code)
        if status:
            _entry(journal)["status"] = "failed"
            journal.finish_background(status)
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
    """Record a submission before it is sent, and its ID before the first poll.

    The checkpoint gets hashes of the request and its files. It never gets the key or the prompt.
    """

    def __init__(self, journal, args, files, filtering):
        self.journal = journal
        self.files = files
        self.filtering = filtering
        # The command that reads the proposal later does not know the repair options of this one.
        _recovery._repair_settings(journal, args, generating=True)

    def generate(self, **request):
        with _final_failures(self.journal):
            return _background.generate(before_submit=self.submitting, on_accepted=self.accepted, **request)

    def _save(self):
        try:
            self.journal.save()
        except OSError as exc:
            raise Refusal("checkpoint_write_failed") from exc

    def submitting(self, body, window):
        state = self.journal.data
        correction = bool(state["rounds"])
        if correction:
            inputs = {path: item["applied_sha256"] for path, item in state["rounds"][-1]["files"].items()
                      if item["applied_sha256"] is not None}
        else:
            inputs = {core.absolute_to_relative(path): digest(text) for path, text in self.files}
        # A stop during the POST must never look like permission to send it again.
        state["background"] = dict(
            phase="correction" if correction else "generation", status="submission_uncertain",
            started_at=datetime.now(timezone.utc).isoformat(), model=body["model"],
            request_sha256=hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest(),
            completion_window=window, inputs=inputs, filter=None if correction else self.filtering,
        )
        self._save()

    def accepted(self, response_id):
        self.journal.data["background"].update(status="accepted", response_id=response_id)
        try:
            self._save()
        except Refusal:
            print("OpenAI accepted the request, but saving its ID failed. If patchling-apply --status does not show it "
                  "as accepted, check provider history before starting another paid run.")
            raise


def describe(journal):
    """List the fields that are safe to print. The response ID and the file list stay private."""
    job = journal.data.get("background")
    if not job:
        raise Refusal("no_background_job")
    info = {key: job[key] for key in ("phase", "status", "started_at", "model", "request_sha256", "completion_window")}
    info["can_reconnect"] = journal.can_reconnect()
    if job["status"] == "completed":
        state = journal.data["rounds"][int(job["phase"] == "correction")]
        info["proposal_sha256"] = state["proposal_sha256"]
        if "preflight_error" in state:
            info["preflight_error"] = state["preflight_error"]
    return info


def _retrieve(journal, job, timeout):
    cache = {}
    start = time.monotonic()
    try:
        with _final_failures(journal), cli_diagnostics(False) as log:
            response = _background.retrieve(job["response_id"], api_key=os.environ.get("OPENAI_API_KEY"),
                                            timeout=timeout, completion_window=job["completion_window"])
            _, diff, prompt, completion, total = core._parse_diff_response(response, start, None, log, cache)
    except _background.BackgroundError as exc:
        print("Set OPENAI_API_KEY for the account that submitted the proposal."
              if exc.code == "missing_provider_key" else exc)
        raise Refusal(exc.code) from exc
    except IncompleteCompletionError as exc:
        print(exc)
        raise Refusal("background_failed") from exc
    except (_background.httpx.HTTPError, ValueError, TypeError) as exc:
        raise Refusal("retrieval_failed") from exc
    generation = dict(model=job["model"], prompt_tokens=prompt, completion_tokens=completion, total_tokens=total)
    if cache:
        generation["prompt_tokens_details"] = cache
    _entry(journal).update(generation, status="received")
    return diff, generation


def _reconnect(journal, args, report):
    job = describe(journal)
    if not job["can_reconnect"]:
        if "preflight_error" in job:
            raise Refusal(job["preflight_error"])
        if job["status"] == "completed":
            print("The proposal is already in the checkpoint. No request sent.")
            return
        print("There is no response to read. Check provider history before starting another paid run.")
        raise Refusal("background_" + job["status"])
    job = journal.data["background"]
    if job["status"] == "completed":
        print("The proposal is already in the checkpoint. No request sent. Checking its files again.")
        _save(journal, args, job)
        return
    diff, generation = _retrieve(journal, job, args.generation_timeout)
    report[job["phase"]] = generation
    try:
        correction = job["phase"] == "correction"
        if correction:
            files = {path: journal.blob(sha) for path, sha in job["inputs"].items()}
            _recovery.check_correction(diff, journal.proposal(0), files)
        elif not diff.strip():
            raise Refusal("empty_proposal")
    except Refusal as exc:
        _entry(journal).update(status="failed", reason=str(exc))
        journal.finish_background("failed")
        journal.save()
        raise
    _save(journal, args, job, diff=diff, generation=generation, filtering=job["filter"])


def _save(journal, args, job, **proposal):
    """Bind the proposal to the files that its author saw. Without a proposal, use the one in the checkpoint."""
    name = "correction.patch" if job["phase"] == "correction" else "proposal.patch"
    try:
        # The same checks as for a run that was never interrupted. Only a
        # separate --resume can write project files or run a validator.
        _recovery.prepare(journal, args, original_hashes=job["inputs"], **proposal)
    except Refusal:
        if journal.can_reconnect():
            print(f"Saved the proposal as {name} in the checkpoint, but could not save or read its source files. "
                  "Check the disk, then run the same command again. It will not send a request.")
        elif "preflight_error" in describe(journal):
            print(f"Saved the proposal as {name} in the checkpoint, but it cannot be resumed. "
                  "Check it against the current files.")
        raise
    print(f"Saved the proposal as {name} in the checkpoint. No project files changed. After reviewing it, run "
          f"{shlex.join(['patchling-apply', '--resume', args.reconnect, '--check', '--diagnostics'])}.")


def command(args, report):
    """Run `patchling-apply --status DIR` or `patchling-apply --reconnect DIR`."""
    offline = args.status is not None
    journal = Journal(args.status if offline else args.reconnect, args.project_dir, resume=True, check=offline)
    with journal.open(status=offline):
        report["background"] = describe(journal)
        try:
            if not offline:
                _reconnect(journal, args, report)
        finally:
            report.update(background=describe(journal), recovery=journal.usage())
        report["ok"] = True
        return 0
