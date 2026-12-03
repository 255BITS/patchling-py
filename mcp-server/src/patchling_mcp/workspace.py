"""Scope filesystem operations to an operator-selected POSIX directory."""

from __future__ import annotations

import os
import secrets
import stat
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

MAX_BYTES = 16 * 1024 * 1024
MAX_FILES = 128


def check_path(path: str) -> None:
    if (
        not path
        or any(ord(c) < 32 for c in path)
        or "\\" in path
        or PureWindowsPath(path).drive
        or any(part in {"", ".", "..", ".git"} for part in path.casefold().split("/"))
    ):
        raise ValueError(f"Unsafe workspace-relative path: {path!r}")


def check_scope(paths) -> None:
    if not 0 < len(paths) <= MAX_FILES or len(set(paths)) != len(paths):
        raise ValueError(f"Select 1 to {MAX_FILES} distinct file paths")
    for path in paths:
        check_path(path)


@contextmanager
def directory_chain(fd, parts):
    with ExitStack() as stack:
        for part in parts:
            fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            stack.callback(os.close, fd)
        yield fd


def open_root(root: Path) -> int:
    if not root.is_absolute() or ".." in root.parts:
        raise ValueError("--root must be an absolute path to an existing directory")
    if os.name != "posix" or not hasattr(os, "O_NOFOLLOW"):
        raise ValueError("Workspace confinement requires POSIX no-follow directory access")
    # Pin each component from / without following symlinks during startup.
    anchor = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        with directory_chain(anchor, root.parts[1:]) as fd:
            return os.dup(fd)
    finally:
        os.close(anchor)


@contextmanager
def parent_directory(root_fd, path):
    *parents, name = path.split("/")
    with directory_chain(root_fd, parents) as fd:
        yield fd, name


def version(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def status(fd, name):
    try:
        return os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


@dataclass
class File:
    text: str | None
    info: os.stat_result | None


def snapshot(root_fd, paths, *, allow_missing=False):
    check_scope(paths)
    files = {}
    remaining = MAX_BYTES
    for path in paths:
        with parent_directory(root_fd, path) as (fd, name):
            info = status(fd, name)
            if info is None and allow_missing:
                files[path] = File(None, None)
                continue
            if info is None:
                raise ValueError(f"Missing file: {path}")
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError(f"Expected a regular file with a single hard link: {path}")
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(name, flags, dir_fd=fd), "rb") as f:
                if version(os.fstat(f.fileno())) != version(info):
                    raise ValueError(f"File changed while opening: {path}")
                if info.st_size > remaining:
                    raise ValueError("Selected files exceed the size limit")
                data = f.read(remaining + 1)
                if len(data) != info.st_size or version(os.fstat(f.fileno())) != version(info):
                    raise ValueError(f"File changed while reading: {path}")
            remaining -= len(data)
            if b"\x00" in data:
                raise ValueError(f"Expected a UTF-8 text file: {path!r}")
            files[path] = File(data.decode("utf-8"), info)
    return files


@contextmanager
def staged(fd, text, mode):
    if text is None:
        yield None
        return
    tmp = ".patchling-" + secrets.token_hex(16)
    raw_fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd)
    try:
        with os.fdopen(raw_fd, "wb") as f:
            f.write(text.encode("utf-8"))
            f.flush()
            os.fchmod(f.fileno(), mode)
        yield tmp
    finally:
        if status(fd, tmp) is not None:
            os.unlink(tmp, dir_fd=fd)


def install(fd, name, tmp, *, creating):
    if tmp is None:
        os.unlink(name, dir_fd=fd)
    elif creating:
        os.link(tmp, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
    else:
        os.replace(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)


def verify(fd, name, expected):
    current = status(fd, name)
    if (
        (current is None) != (expected is None)
        or current is not None
        and version(current) != version(expected)
    ):
        raise ValueError(f"File changed since it was read: {name!r}")


def commit(root_fd, before, changes):
    """Prepare replacements and recovery copies before modifying any target."""
    import fcntl

    with ExitStack() as stack:
        fcntl.flock(root_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stack.callback(fcntl.flock, root_fd, fcntl.LOCK_UN)
        pending = []
        for path, original in before.items():
            fd, name = stack.enter_context(parent_directory(root_fd, path))
            verify(fd, name, original.info)
            if path in changes:
                mode = original.info.st_mode & 0o777 if original.info else 0o600
                tmp = stack.enter_context(staged(fd, changes[path], mode))
                backup = stack.enter_context(staged(fd, original.text, mode))
                pending.append((path, fd, name, original.info, tmp, backup))
        applied = []
        try:
            for path, fd, name, expected, tmp, backup in pending:
                with parent_directory(root_fd, path) as (current_fd, _):
                    if not os.path.samestat(os.fstat(fd), os.fstat(current_fd)):
                        raise ValueError(f"Directory changed since staging: {path}")
                verify(fd, name, expected)
                install(fd, name, tmp, creating=expected is None)
                applied.append((fd, name, backup, status(fd, name)))
        except Exception:
            unrestored = []
            for fd, name, backup, installed in reversed(applied):
                try:
                    verify(fd, name, installed)
                    install(fd, name, backup, creating=installed is None)
                except (OSError, ValueError):
                    unrestored.append(name)
            if unrestored:
                raise RuntimeError(
                    f"Concurrent change or I/O failure prevented rollback: {unrestored!r}"
                )
            raise
