"""Private, authenticated checkpoints for the filesystem CLI only."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path

from ._hunks import digest


class Refusal(ValueError):
    """Stable, non-sensitive reason suitable for the diagnostic receipt."""


def _private(path, *, directory=False):
    info = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if (not kind(info.st_mode) or (not directory and info.st_nlink != 1)
            or (os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077))):
        raise Refusal("unsafe_recovery_file")


def direct(path):
    """Do not follow directory links when reopening a caller-selected location."""
    path = Path(path).absolute()
    if any(p.is_symlink() for p in [path, *path.parents]) or path.resolve() != Path(os.path.abspath(path)):
        raise Refusal("unsafe_path")
    return path.resolve()


def _sync(directory):
    if os.name == "posix":
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def publish(path, data, *, replace=False):
    """Install a complete private file, never truncating a concurrent writer."""
    fd, name = tempfile.mkstemp(prefix=".patchling-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        if replace:
            os.replace(name, path)
        else:
            os.link(name, path)
    finally:
        Path(name).unlink(missing_ok=True)
    _sync(path.parent)


def _key_path():
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(base) / "patchling" / "recovery.key"


def _key(create):
    # Keep the trust anchor out of the editable recovery directory. No API
    # credentials, command lines or provider addresses enter this store.
    path = direct(_key_path())
    if create:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _private(path.parent, directory=True)
    if create and not path.exists():
        try:
            publish(path, secrets.token_bytes(32))
        except FileExistsError:
            pass
    _private(path)
    data = path.read_bytes()
    if len(data) != 32:
        raise Refusal("invalid_recovery_key")
    return data


def _encode(data):
    return (json.dumps(data, sort_keys=True, ensure_ascii=True, separators=(",", ":")) + "\n").encode()


def check_new(directory):
    path = direct(directory)
    if (os.path.lexists(path) or not path.parent.is_dir() or not os.access(path.parent, os.W_OK | os.X_OK)
            or _key_path().resolve().is_relative_to(path)):
        raise Refusal("recovery_directory_unavailable")
    return path


class Journal:
    """One manifest replacement is the commit point for all referenced blobs."""

    def __init__(self, directory, root, *, resume=False, check=False):
        self.path = direct(directory) if resume else check_new(directory)
        self.root = Path(root).resolve(strict=True)
        self.resume = resume
        self.check = check
        self._previous = None
        self._manifest = self.path / "manifest.json"
        self._binding = _encode([str(self.root), str(self.path)])
        self.data = dict(version=1, rounds=[], requests=[], validation=[])
        self._key = None

    @contextmanager
    def open(self, *, status=False):
        """Lock and verify the checkpoint. With `status`, only read its last saved manifest."""
        if status and not (self.resume and self.check):
            raise ValueError("A status read must be read-only.")
        marker = self.path / ".patchling-recovery"
        if not self.resume:
            self.path.mkdir(mode=0o700)
            _sync(self.path.parent)
            publish(marker, b"1\n")
        _private(self.path, directory=True)
        _private(marker)
        self._key = _key(not self.resume)
        self._identity = self.path.stat()
        # The kernel releases this lock on a crash. Check mode never creates
        # the marker or rewrites the manifest.
        with marker.open("rb") as lock:
            # A run holds the lock for as long as it polls. Its manifest is
            # replaced as a whole, so a status read does not need the lock.
            if not status:
                self._lock(lock)
            self._marker = os.fstat(lock.fileno())
            if lock.read(3) != b"1\n":
                raise Refusal("invalid_manifest")
            if self.resume:
                self._load(status=status)
            yield self

    def _lock(self, lock):
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                mode = fcntl.LOCK_SH if self.check else fcntl.LOCK_EX
                fcntl.flock(lock.fileno(), mode | fcntl.LOCK_NB)
        except OSError as exc:
            raise Refusal("recovery_busy") from exc

    def _verify_dir(self):
        _private(self.path, directory=True)
        if self.path != direct(self.path) or not os.path.samestat(self._identity, self.path.stat()):
            raise Refusal("unsafe_recovery_file")
        marker = self.path / ".patchling-recovery"
        _private(marker)
        if not os.path.samestat(self._marker, marker.stat()):
            raise Refusal("unsafe_recovery_file")

    def reserve(self, targets):
        for path in targets:
            target = (self.root / path).resolve()
            if (target.is_relative_to(self.path) or self.path.is_relative_to(target)
                    or target == _key_path().resolve()):
                raise Refusal("reserved_path")

    def _seal(self, data):
        return hmac.new(self._key, self._binding + _encode(data), hashlib.sha256).hexdigest()

    def _load(self, *, status=False):
        try:
            _private(self._manifest)
            self._previous = self._manifest.read_bytes()
            stored = json.loads(self._previous)
            seal = stored.pop("seal")
            if (not hmac.compare_digest(seal, self._seal(stored))
                    or _encode({**stored, "seal": seal}) != self._previous
                    or stored["version"] != 1 or not (stored["rounds"] or stored.get("author"))):
                raise Refusal("invalid_manifest")
            self.data = stored
            if not status:
                self.verify_inputs()
        except Refusal:
            raise
        except (KeyError, ValueError, TypeError, AttributeError, OSError, RecursionError) as exc:
            raise Refusal("invalid_manifest") from exc

    def verify(self):
        self._verify_dir()
        if self._previous is not None:
            _private(self._manifest)
            if self._manifest.read_bytes() != self._previous:
                raise Refusal("invalid_manifest")

    def verify_inputs(self):
        self.verify()
        verified = set()
        for i, state in enumerate(self.data["rounds"]):
            self.proposal(i)
            for item in state["files"].values():
                for field in ("initial_sha256", "source_sha256", "staged_sha256"):
                    sha = item.get(field)
                    if sha is not None and sha not in verified:
                        self.blob(sha)
                        verified.add(sha)

    def save(self):
        if self.check:
            return
        self.verify()
        self.data["usage"] = self.usage()
        state = _encode({**self.data, "seal": self._seal(self.data)})
        if state != self._previous:
            publish(self._manifest, state, replace=self._previous is not None)
            self._previous = state

    def usage(self):
        requests = self.data["requests"]
        initial = (self.data["rounds"][0].get("generation") if self.data["rounds"]
                   else self.data.get("author"))
        generations = [g for g in (initial, self.data.get("correction")) if g]
        return dict(generations=len(generations), repairs=len(requests),
                    generation_tokens=sum(g.get("total_tokens", 0) for g in generations),
                    unknown=sum(r["status"] in ("unknown", "in_flight") for r in requests)
                    + sum(g.get("status") in ("in_flight", "unknown") for g in generations),
                    **{key: sum(r["usage"][key] for r in requests) for key in (
                        "prompt_tokens", "completion_tokens", "total_tokens", "replies", "with_usage")})

    def can_reconnect(self, *, saved=False):
        """Whether a reconnect can finish the job. With `saved`, ask the manifest on disk and not this process."""
        data = json.loads(self._previous or b"{}") if saved else self.data
        job = data.get("background", {})
        if job.get("status") == "completed":
            # The proposal is here. The hashes of its inputs make it safe to check them again.
            return data["rounds"][-1].get("preflight_error") == "preflight_interrupted"
        return job.get("status") == "accepted"

    def finish_background(self, status):
        """Drop the private response ID together with the outcome that makes it useless."""
        job = self.data.get("background")
        if job and job["status"] != "completed":
            job.pop("response_id", None)
            job["status"] = status

    def add_round(self, text, generation=None, filtering=None):
        self._verify_dir()
        name = "correction.patch" if self.data["rounds"] else "proposal.patch"
        try:
            publish(self.path / name, text.encode())
        except FileExistsError:
            # A reconnect can stop after saving the proposal and before the
            # manifest. The next one reads the same bytes, or refuses.
            if not self.resume:
                raise
            self._read(name, digest(text))
        self.finish_background("completed")
        state = dict(proposal_sha256=digest(text), generation=generation, filter=filtering, files={})
        self.data.pop("author", None)
        self.data["rounds"].append(state)
        return state

    def proposal(self, index):
        name = "correction.patch" if index else "proposal.patch"
        return self._read(name, self.data["rounds"][index]["proposal_sha256"])

    def _read(self, name, expected):
        self._verify_dir()
        path = self.path / name
        _private(path)
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != expected:
            raise Refusal("digest_mismatch")
        return data.decode()

    def blob(self, sha):
        return None if sha is None else self._read(f"{sha}.txt", sha)

    def snapshot(self, text):
        sha = digest(text)
        if sha is not None and not self.check:
            self._verify_dir()
            path = self.path / f"{sha}.txt"
            if not path.exists():
                publish(path, text.encode())
            else:
                self.blob(sha)
        return sha
