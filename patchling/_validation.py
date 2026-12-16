"""One bounded, caller-selected validation command. No shell or inherited keys."""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import subprocess
import threading
from pathlib import Path

from ._journal import Refusal, direct


def redact(text):
    for name, value in os.environ.items():
        if value and re.search(r"(?:API_KEY|TOKEN|PASSWORD|SECRET)$", name, re.I):
            text = text.replace(value, "[redacted]")
    return re.sub(r"(?i)\b(?:sk-[\w-]{8,}|(?:api[_-]?key|password|token|secret)\s*[:=]\s*\S+)",
                  "[redacted]", text)


def working_directory(root, name):
    root = Path(root).resolve()
    cwd = direct(root / name)
    if not cwd.is_relative_to(root) or not cwd.is_dir():
        raise Refusal("invalid_validation_cwd")
    return cwd


def _command(args, root):
    """Drain without retaining unbounded output, even if a child fills a pipe."""
    cwd = working_directory(root, args.validation_cwd)
    env = {"PATH": os.defpath, "LANG": "C.UTF-8"}
    if os.name == "nt":
        env["SystemRoot"] = os.environ["SystemRoot"]
    try:
        proc = subprocess.Popen(args.validate, cwd=cwd, shell=False, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
    except (OSError, ValueError):
        return "launch_failed", None, b"", False

    limit = args.validation_output_limit
    output = bytearray()

    def drain():
        with proc.stdout as pipe:
            while block := pipe.read1(8192):
                remaining = limit + 1 - len(output)
                if remaining > 0:
                    output.extend(block[:remaining])

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    try:
        code = proc.wait(timeout=args.validation_timeout)
        status = "passed" if code == 0 else "nonzero_exit"
    except subprocess.TimeoutExpired:
        code, status = None, "timeout"
    finally:
        if proc.poll() is None:
            if os.name == "posix":
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                proc.kill()
            proc.wait()
        reader.join(timeout=1)
    return status, code, bytes(output[:limit]), len(output) > limit or reader.is_alive()


def validate(args, root, journal):
    # Never load argv from model output, the diff, or a checkpoint.
    identity = hashlib.sha256(json.dumps(
        [args.validate, args.validation_cwd, args.validation_timeout, args.validation_output_limit]
    ).encode()).hexdigest()
    if journal:
        history = journal.data["validation"]
        number = len(journal.data["rounds"])
        prior = next((v for v in history if v["round"] == number and v["id"] == identity), None)
        if prior is not None:
            return prior, ""
        result = dict(round=number, id=identity, status="interrupted")
        history.append(result)
        journal.save()
    else:
        result = {}

    status, code, output, truncated = _command(args, root)
    result.update(status=status, exit_code=code, output_bytes=len(output),
                  output_sha256=hashlib.sha256(output).hexdigest(), truncated=truncated)
    if journal:
        journal.save()
    message = redact(output.decode("utf-8", errors="replace"))
    return result, message.encode()[:args.validation_output_limit].decode(errors="ignore")
