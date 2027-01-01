"""Opt-in per-file relevance filter.

Python counterpart of the JS library's ``filterRelevant``. For each candidate
file, a cheap OpenAI-compatible model is asked whether the file is relevant
to the task. The result keeps ``yes`` and uncertain answers, plus files
included by policy. Callers decide which file map to pass to each step.

Prompt version 4. The default budget is 1024 output tokens. Hy4 Flash and
MiMo 2.6 Flash and Pro use ``reasoning_effort="none"``, other models use ``"low"``. A 4xx that
names the parameter or a client rejecting the keyword triggers one retry
without it. The cache key is
the SHA-256 of length-prefixed fields: prompt version, model, token limit,
the effort actually sent (empty when omitted), task,
path, mode (``full``, ``truncated``, or ``binary``), the preview note, and
the exact body sent. A decision is a leading standalone yes/no after the
supported wrappers, including a quoted decision followed by a reason.
Anything else is malformed: the file is included, ``failed_open`` is set, and
the decision is not cached. Non-string message content is that same failure.
A cache read error is a miss and the model is called; a cache write error is
logged and does not abort the run. A truncated UTF-8 tail keeps the valid
prefix (``b"a\\xc3"`` is ``"a"``). Any other invalid UTF-8 in a byte payload
is binary. ``on_binary="include"`` returns those original bytes unchanged.
A leading UTF-8 BOM (U+FEFF) stays in decoded text. Ignored paths are
excluded before their bytes are decoded.
"""

from __future__ import annotations

import asyncio
import hashlib
from contextlib import contextmanager, nullcontext
import inspect
import json
import logging
import os
import re
import secrets
import socket
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from functools import partial
from typing import Awaitable, Callable, Iterable, Optional

from . import _decisions
from ._completion import IncompleteCompletionError, check_finish_reason, token_counts
from ._lazy import bind_exports
from .env import DEFAULT_MODEL
from .prompts import model_user_prompt

DEFAULT_FILTER_MODEL = DEFAULT_MODEL
DEFAULT_CONCURRENCY = 8
DEFAULT_MAX_BYTES = 200_000
DEFAULT_MAX_TOKENS = 12_000
DEFAULT_MAX_OUTPUT_TOKENS = 1024
REASONING_EFFORT = "none"  # Default for DEFAULT_FILTER_MODEL.
_AUTO_EFFORT = object()  # None explicitly omits the parameter.
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_RETRY_BACKOFF = 0.5
# Bump when the prompt or the yes/no contract changes so old cache rows miss.
PROMPT_VERSION = "4"
DEFAULT_BASE_URL = "https://nano-gpt.com/api/v1/"

# Canonical skip list, shared with the JS filter. Case-insensitive.
# ``**`` crosses directories; ``*`` does not. Callers can replace this tuple,
# or pass an empty sequence to disable it.
DEFAULT_SKIP_PATTERNS = (
    "**/package-lock.json",
    "**/yarn.lock",
    "**/pnpm-lock.yaml",
    "**/bun.lock",
    "**/bun.lockb",
    "**/npm-shrinkwrap.json",
    "**/Cargo.lock",
    "**/Gemfile.lock",
    "**/poetry.lock",
    "**/Pipfile.lock",
    "**/composer.lock",
    "**/go.sum",
    "**/uv.lock",
    "**/pdm.lock",
    "**/flake.lock",
    "**/pubspec.lock",
    "**/packages.lock.json",
    "**/Package.resolved",
    "**/*.min.js",
    "**/*.min.mjs",
    "**/*.min.css",
    "**/*.map",
    "**/dist/**",
    "**/build/**",
    "**/.next/**",
    "**/coverage/**",
    "**/__pycache__/**",
    "**/*.pyc",
    "**/*.pyo",
    "**/*.generated.*",
)

_log = logging.getLogger(__name__)


def _length_prefixed(fields: list[str]) -> bytes:
    """Canonical cache-key encoding: ``<utf-8 byte length>:<bytes>\\n`` per field."""
    chunks: list[bytes] = []
    for field in fields:
        raw = field.encode("utf-8")
        chunks.append(f"{len(raw)}:".encode("ascii"))
        chunks.append(raw)
        chunks.append(b"\n")
    return b"".join(chunks)

_POLICIES = ("include", "exclude", "truncate")

_THINK_BLOCK = re.compile(r"<think\b[^>]*>.*?</think>", re.IGNORECASE | re.DOTALL)
_THINK_OPEN = re.compile(r"<think\b[^>]*>.*\Z", re.IGNORECASE | re.DOTALL)
_THINKING_BLOCK = re.compile(r"<thinking\b[^>]*>.*?</thinking>", re.IGNORECASE | re.DOTALL)
_THINKING_OPEN = re.compile(r"<thinking\b[^>]*>.*\Z", re.IGNORECASE | re.DOTALL)
_ANSWER_PREFIX = re.compile(
    r"^(?:answer|decision)\s*[:\-]\s*",
    re.IGNORECASE,
)
_FENCE_LINE = re.compile(r"^```[a-zA-Z0-9_-]*\s*$")

_SYSTEM_PROMPT = (
    "You are a relevance filter for a code-editing task. "
    "Decide whether the given file must be read or edited to accomplish the task, "
    "or is necessary context for that edit. "
    'Reply with a single line that starts with exactly "yes" or exactly "no", '
    "followed by a short reason. "
    'Answer "yes" when the file is likely to need changes or is required context. '
    'Answer "no" when it is unrelated. Do not write a diff.'
)


@dataclass
class RelevanceDecision:
    """One file's relevance judgment.

    ``decision`` is ``"yes"`` (send the file on to generate_diff / smartapply)
    or ``"no"``. ``reason`` is a short explanation; ``raw`` is the model text
    before parsing, when a model was called. ``tokens`` is the total token
    count reported for that call (0 if missing or no call was made).
    ``cached`` is true when the
    judgment was reused. ``skipped_reason`` is set when the file was not sent
    in full (``binary``, ``oversize``, ``truncated``, ``ignored``, ``budget`` or ``kept``).
    ``error`` is set when the call failed or the answer was empty or
    malformed; the file is still included. ``failed_open`` marks that case.
    """

    path: str
    decision: str
    reason: str = ""
    raw: Optional[str] = None
    tokens: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached: bool = False
    skipped_reason: Optional[str] = None
    error: Optional[str] = None
    failed_open: bool = False
    cache_key: Optional[str] = None
    probability: Optional[float] = None

    def to_dict(self) -> dict:
        data = asdict(self)
        data.pop("cache_key", None)
        if data.get("probability") is None:
            data.pop("probability", None)
        return data


@dataclass
class FilterRelevantResult:
    """Filtered file map plus the per-file decisions, in input order."""

    files: dict
    decisions: list
    model: str
    errors: list = field(default_factory=list)
    rejected_status: Optional[int] = None

    def __post_init__(self):
        if not self.errors:
            self.errors = [d for d in self.decisions if d.error]

    @property
    def billed_prompt_tokens(self) -> int:
        return sum(d.prompt_tokens for d in self.decisions if not d.cached)

    @property
    def billed_completion_tokens(self) -> int:
        return sum(d.completion_tokens for d in self.decisions if not d.cached)

    @property
    def billed_tokens(self) -> int:
        return sum(d.tokens for d in self.decisions if not d.cached)

    @property
    def failed_open(self) -> list:
        """Files included because the call failed or the answer was empty or malformed."""
        return [d for d in self.decisions if d.failed_open]

    def to_dict(self) -> dict:
        return {
            "model": self.model,
            "files": list(self.files.keys()),
            "decisions": [d.to_dict() for d in self.decisions],
            "billed_tokens": self.billed_tokens,
            "billed_prompt_tokens": self.billed_prompt_tokens,
            "billed_completion_tokens": self.billed_completion_tokens,
            "errors": [d.to_dict() for d in self.errors],
            "failed_open": len(self.failed_open),
            **({"rejected_status": self.rejected_status} if self.rejected_status else {}),
        }


_CACHE_LOCK_WAIT_SECONDS = 2.0
_CACHE_LOCK_POLL_SECONDS = 0.01
_CACHE_CLAIM_NAME = re.compile(r"[a-f0-9]{32}\.json\Z")
_CACHE_TEMP_NAME = re.compile(r"\.[a-f0-9]{32}\.tmp\Z")
_CACHE_MAX_TICKET = (1 << 53) - 1  # The shared JS safe-integer range.


def _cache_pid_scope():
    if sys.platform == "linux":
        try:
            return "linux:" + os.readlink("/proc/self/ns/pid")
        except OSError:
            return None  # Unknown PID namespace: never reap its claims.
    return sys.platform


def _valid_cache_claim(value, name):
    return (
        isinstance(value, dict)
        and type(value.get("version")) is int and value["version"] == 1
        and isinstance(value.get("hostname"), str) and bool(value["hostname"])
        and (value.get("pid_scope") is None or (
            isinstance(value.get("pid_scope"), str) and bool(value["pid_scope"])))
        and "pid_scope" in value
        and type(value.get("pid")) is int and 0 < value["pid"] <= _CACHE_MAX_TICKET
        and type(value.get("ticket")) is int and 0 <= value["ticket"] <= _CACHE_MAX_TICKET
        and isinstance(value.get("token"), str)
        and _CACHE_CLAIM_NAME.fullmatch(name) is not None
        and name == value["token"] + ".json"
    )


def _dead_cache_owner(claim, owner):
    # CPython Windows implements most signals with TerminateProcess; signal 0
    # is not a safe existence probe there. Unknown platforms remain manual-only.
    if os.name != "posix":
        return False
    if (claim["hostname"] != owner["hostname"] or not owner["pid_scope"]
            or claim["pid_scope"] != owner["pid_scope"]):
        return False
    try:
        os.kill(claim["pid"], 0)
    except ProcessLookupError:
        return True
    except (PermissionError, OSError, OverflowError):
        return False  # Unknown/EPERM is not evidence of death.
    return False


def _cache_claims(directory, owner):
    claims, unknown = [], False
    for name in os.listdir(directory):
        if _CACHE_TEMP_NAME.fullmatch(name):
            continue
        path = os.path.join(directory, name)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                claim = json.load(handle)
        except FileNotFoundError:
            continue
        except (OSError, ValueError, UnicodeError):
            unknown = True
            continue
        if not _valid_cache_claim(claim, name):
            unknown = True
            continue
        if claim["token"] != owner["token"] and _dead_cache_owner(claim, owner):
            # The unique token is never reused: concurrent reapers cannot
            # remove a new owner's replacement lock (the stale-lock ABA race).
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            continue
        claims.append(claim)
    return claims, unknown


@contextmanager
def _cache_write_lock(target):
    """The shared JS/Python local-filesystem bakery-lock protocol."""
    directory = target + ".lock"
    os.makedirs(directory, exist_ok=True)
    owner = {"version": 1, "hostname": socket.gethostname(), "pid_scope": _cache_pid_scope(),
             "pid": os.getpid(), "token": secrets.token_hex(16), "ticket": 0}
    claim_path = os.path.join(directory, owner["token"] + ".json")
    temporary = os.path.join(directory, "." + owner["token"] + ".tmp")

    def publish():
        try:
            with open(temporary, "x", encoding="utf-8") as handle:
                json.dump(owner, handle)
            os.replace(temporary, claim_path)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass

    deadline = time.monotonic() + _CACHE_LOCK_WAIT_SECONDS

    def wait():
        if time.monotonic() >= deadline:
            raise TimeoutError("Timed out waiting for relevance cache lock: " + target)
        time.sleep(_CACHE_LOCK_POLL_SECONDS)

    try:
        publish()  # ticket 0 announces that this contender is choosing.
        while True:
            claims, unknown = _cache_claims(directory, owner)
            if unknown:
                wait()
                continue
            greatest = max((claim["ticket"] for claim in claims), default=0)
            if greatest >= _CACHE_MAX_TICKET:
                raise OverflowError("Relevance cache lock ticket exhausted")
            owner["ticket"] = greatest + 1
            publish()
            break
        while True:
            claims, unknown = _cache_claims(directory, owner)
            if not any(claim["token"] == owner["token"] and claim["ticket"] == owner["ticket"]
                       for claim in claims):
                raise RuntimeError("Relevance cache lock claim was removed")
            earlier = any(claim["token"] != owner["token"] and (
                claim["ticket"] == 0
                or (claim["ticket"], claim["token"]) < (owner["ticket"], owner["token"]))
                for claim in claims)
            if not unknown and not earlier:
                yield
                break
            wait()
    finally:
        try:
            os.unlink(claim_path)
        except FileNotFoundError:
            pass


def _cache_entries_on_disk(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except FileNotFoundError:
        return {}
    except (ValueError, UnicodeError):
        return {}
    entries = payload.get("entries") if isinstance(payload, dict) else None
    return dict(entries) if isinstance(entries, dict) else {}


class RelevanceCache:
    """In-memory relevance cache with an optional on-disk JSON file.

    The key is the SHA-256 of the exact classification inputs. Each field is
    written as ``<utf-8 byte length>:<bytes>`` and a newline, in this order:
    prompt version, model, output-token limit, the effort actually sent,
    task, file path, mode (``full``, ``truncated``, or ``binary``), the
    preview note (empty when there is none), and the body sent to the model.
    A full file and a truncated file that happen to show the same bytes do
    not share a key. Lookups try the requested effort first, then the empty
    effort used when that setting was rejected. Fallback and error decisions are
    not stored. A disk read or write failure is logged and does not raise.
    """

    def __init__(self, path: Optional[os.PathLike | str] = None):
        self.path = os.fspath(path) if path else None
        if self.path:
            # Bind the directory before loading. A later chdir must not redirect
            # the merge. Resolve parent links before interpreting any '..'.
            parent, name = os.path.split(self.path)
            self.path = os.path.join(os.path.realpath(parent), name)
        self._entries: dict = {}
        self._dirty: dict = {}
        self._lock = threading.Lock()
        if self.path and os.path.exists(self.path):
            self._load()

    @staticmethod
    def make_key(
        model: str,
        task: str,
        content: str,
        path: str,
        max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
        prompt_version: str = PROMPT_VERSION,
        effort=_AUTO_EFFORT,
        mode: str = "full",
        note: str = "",
    ) -> str:
        """Hash the exact inputs that produced a classification.

        ``content`` is the body sent to the model. ``effort`` is the
        ``reasoning_effort`` value actually sent. It defaults to the model's
        setting. Pass ``None`` for omission. ``mode`` is ``full``, ``truncated``, or
        ``binary``. ``note`` is the preview note, or empty.
        """
        fields = [
            str(prompt_version),
            str(model),
            str(max_output_tokens),
            _resolve_effort(model, effort) or "",
            task,
            str(path),
            str(mode or "full"),
            "" if note is None else str(note),
            content,
        ]
        return hashlib.sha256(_length_prefixed(fields)).hexdigest()

    def get(self, key: str):
        with self._lock:
            record = self._entries.get(key)
            return dict(record) if record else None

    def put(self, key: str, record: dict) -> None:
        with self._lock:
            self._entries[key] = dict(record)
            self._dirty[key] = self._entries[key]

    # The CLI additionally checks that the current file is still a cache.
    _entries_for_merge = staticmethod(_cache_entries_on_disk)

    def flush(self) -> None:
        """Merge dirty entries into the latest version-1 file; failures stay retryable."""
        if not self.path:
            return
        with self._lock:
            if not self._dirty:
                return
            target = self.path
            directory = os.path.dirname(target) or "."
            tmp = None
            try:
                os.makedirs(directory, exist_ok=True)
                with _cache_write_lock(target):
                    entries = self._entries_for_merge(target)
                    entries.update(self._dirty)
                    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".relevance-cache-", suffix=".tmp")
                    with os.fdopen(fd, "w", encoding="utf-8") as handle:
                        json.dump({"version": 1, "entries": entries}, handle)
                    os.replace(tmp, target)
                    tmp = None
                    self._entries = entries
                    self._dirty.clear()
            except Exception as exc:
                _log.warning("relevance cache write failed for %s: %s", self.path, exc)
            finally:
                if tmp is not None:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass

    def _load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, ValueError, UnicodeError) as exc:
            _log.warning("relevance cache read failed for %s: %s", self.path, exc)
            return
        entries = payload.get("entries") if isinstance(payload, dict) else None
        if isinstance(entries, dict):
            self._entries = entries


def strip_think_tags(text: str) -> str:
    """Drop ``<think>`` / ``<thinking>`` blocks, including an unclosed tail."""
    if not text:
        return ""
    cleaned = _THINK_BLOCK.sub("", text)
    cleaned = _THINKING_BLOCK.sub("", cleaned)
    cleaned = _THINK_OPEN.sub("", cleaned)
    cleaned = _THINKING_OPEN.sub("", cleaned)
    cleaned = re.sub(r"</think>", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"</thinking>", "", cleaned, flags=re.IGNORECASE)
    return cleaned.strip()


_WRAPPER_PAIRS = (
    ("**", "**"),
    ("__", "__"),
    ("`", "`"),
    ('"', '"'),
    ("'", "'"),
    ("\u201c", "\u201d"),  # “ ”
    ("\u2018", "\u2019"),  # ‘ ’
)
_LEADING_YES_NO = re.compile(r"^(yes|no)(?=$|\s|[.,!:;)])", re.IGNORECASE)


def _peel_wrapping_pair(text: str) -> Optional[str]:
    for opener, closer in _WRAPPER_PAIRS:
        if (
            text.startswith(opener)
            and text.endswith(closer)
            and len(text) >= len(opener) + len(closer)
        ):
            return text[len(opener):-len(closer)]
    return None


def _strip_answer_wrappers(text: str) -> str:
    """Peel whitespace, Answer/Decision prefixes, quotes, bold, and backticks."""
    changed = True
    while changed and text:
        changed = False
        text = text.strip()
        match = _ANSWER_PREFIX.match(text)
        if match:
            text = text[match.end():]
            changed = True
            continue
        peeled = _peel_wrapping_pair(text)
        if peeled is not None:
            text = peeled
            changed = True
    return text.strip()


def _peel_first_token_wrapper(text: str) -> Optional[str]:
    """Drop one wrapper that encloses only the first token, keeping the rest."""
    for opener, closer in _WRAPPER_PAIRS:
        if not text.startswith(opener):
            continue
        rest = text[len(opener):]
        index = rest.find(closer)
        if index < 0:
            continue
        inner = rest[:index]
        if any(ch.isspace() for ch in inner):
            continue
        return inner + rest[index + len(closer):]
    return None


def _leading_yes_no(text: str) -> Optional[str]:
    """Yes or no when that exact word is the first token and then stops.

    The token must be followed by the end of the string, whitespace, or one
    of ``. , ! : ; )``. ``nope`` and ``yes?`` are malformed.
    """
    stripped = _strip_answer_wrappers(text)
    if not stripped:
        return None
    changed = True
    while changed:
        changed = False
        peeled = _peel_first_token_wrapper(stripped)
        if peeled is not None and peeled != stripped:
            stripped = peeled.lstrip()
            changed = True
    match = _LEADING_YES_NO.match(stripped)
    if not match:
        return None
    return match.group(1).lower()


def parse_relevance_answer(raw: str) -> tuple[Optional[str], str]:
    """Parse a yes/no relevance answer.

    Returns ``(decision, cleaned)``. ``decision`` is ``"yes"`` or ``"no"``
    only when the first standalone token, after the supported wrappers, is
    that word. Think tags are removed first, so a "no" inside a think tag
    cannot override a final "yes". A later "no" inside a reason does not
    count. Anything else is malformed (``None``); callers fail open and do
    not cache it.
    """
    from .core import swallow_reasoning

    text = strip_think_tags(raw or "")
    text, _reasoning = swallow_reasoning(text)
    text = text.strip()
    # Drop a wrapping code fence, if the whole answer is fenced.
    lines = text.splitlines()
    if len(lines) >= 2 and _FENCE_LINE.match(lines[0].strip()) and lines[-1].strip() == "```":
        text = "\n".join(lines[1:-1]).strip()
    cleaned = text.strip()
    if not cleaned:
        return None, cleaned
    return _leading_yes_no(cleaned), cleaned


def _check_policy(name: str, value: str) -> str:
    if value not in _POLICIES:
        raise ValueError(f"{name} must be one of {', '.join(_POLICIES)}; got {value!r}")
    return value


def _resolve_model(model: Optional[str]) -> str:
    from .env import get_env

    return model or get_env("PATCHLING_FILTER_MODEL") or DEFAULT_FILTER_MODEL


def output_token_budget(model: Optional[str], requested: int) -> int:
    """Completion budget for a relevance call. Every model uses the same cap."""
    del model
    return int(requested)


def reasoning_effort_for(model: Optional[str]) -> str:
    """Use exact catalog IDs so custom and thinking variants keep their defaults."""
    if model in (DEFAULT_FILTER_MODEL, "xiaomi/mimo-v2.6-flash", "xiaomi/mimo-v2.6-pro"):
        return REASONING_EFFORT
    return "low"


def _resolve_effort(model, effort) -> Optional[str]:
    if effort is _AUTO_EFFORT:
        return reasoning_effort_for(model)
    if effort is not None and not isinstance(effort, str):
        raise TypeError("reasoning_effort must be a string or None")
    return effort or None


def _glob_to_re(pattern: str) -> re.Pattern:
    """Case-folded glob. ``**`` crosses directories; ``*`` does not.

    Same rules as the JS filter: a ``**/`` prefix may match nothing, and
    ``*`` never matches ``/``.
    """
    src = pattern.replace("\\", "/").lower()
    parts = []
    index = 0
    while index < len(src):
        if src.startswith("**/", index):
            parts.append("(?:.*/)?")
            index += 3
            continue
        if src.startswith("**", index):
            parts.append(".*")
            index += 2
            continue
        char = src[index]
        if char == "*":
            parts.append("[^/]*")
        else:
            if char in r"\^$+?.()|{}[]":
                parts.append("\\")
            parts.append(char)
        index += 1
    return re.compile("^" + "".join(parts) + "$")


def path_is_skipped(path: str, patterns) -> bool:
    """Match a skip glob against the full relative path, case-insensitively."""
    normalized = str(path).replace("\\", "/")
    if normalized.startswith("./"):
        normalized = normalized[2:]
    normalized = normalized.lower()
    for pattern in patterns:
        if _glob_to_re(pattern).match(normalized):
            return True
    return False


def _http_status(exc: BaseException) -> Optional[int]:
    status = getattr(exc, "status_code", None)
    if status is None:
        response = getattr(exc, "response", None)
        status = getattr(response, "status_code", None)
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None


def is_transient_error(exc: BaseException) -> bool:
    """Timeouts, rate limits, 5xx responses, and provider billing-reservation 503s."""
    name = type(exc).__name__.lower()
    if isinstance(exc, TimeoutError) or "timeout" in name or "timedout" in name:
        return True
    status_code = _http_status(exc)
    if status_code == 429 or (status_code is not None and status_code >= 500):
        return True
    text = str(exc).lower()
    if "timed out" in text or "timeout" in text:
        return True
    if "billing reservation" in text:
        return True
    if any(token in text for token in (" 502", " 503", " 504", "status 502", "status 503", "status 504")):
        return True
    if text.startswith("502") or text.startswith("503") or text.startswith("504"):
        return True
    return False


def _reasoning_effort_rejected(exc: BaseException) -> bool:
    """The provider refused reasoning_effort. Retry once without it."""
    status = getattr(exc, "status_code", None)
    text = str(exc).lower()
    if "reasoning_effort" not in text and "reasoning effort" not in text:
        return False
    if status is None:
        # Injected clients may only expose the parameter error as text.
        code = re.search(r"\b([45]\d\d)\b", text)
        if code is None:
            return "unsupported" in text or "invalid" in text
        status = code.group(1)
    try:
        return 400 <= int(status) < 500
    except (TypeError, ValueError):
        return False


def _compatible_options(call, **kwargs):
    """Drop keyword arguments the injected client does not accept."""
    try:
        signature = inspect.signature(call)
    except (TypeError, ValueError):
        return kwargs
    params = signature.parameters
    if any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()):
        return kwargs
    return {name: value for name, value in kwargs.items() if name in params}


def _call_compatible(call, **kwargs):
    return call(**_compatible_options(call, **kwargs))


def _resolve_cache(cache):
    if cache is False:
        return None
    if cache is None or cache is True:
        return RelevanceCache()
    if isinstance(cache, RelevanceCache):
        return cache
    if isinstance(cache, (str, os.PathLike)):
        return RelevanceCache(cache)
    raise TypeError("cache must be a RelevanceCache, a filesystem path, None, or False")


def count_tokens(text: str, encoder=None) -> int:
    """Shared token estimate: ``ceil(code points / 4)``.

    ``len`` counts Unicode code points, not UTF-8 bytes or UTF-16 units.
    Empty text is 0. ``encoder`` is ignored. The filter does not use tiktoken.
    """
    del encoder
    if not text:
        return 0
    return (len(text) + 3) // 4


def truncate_utf8(text: str, max_bytes: int) -> str:
    """UTF-8 prefix of at most ``max_bytes``, cut on a code-point boundary.

    An incomplete trailing character is dropped. The result never contains
    U+FFFD.
    """
    if max_bytes <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    end = max_bytes
    start = end - 1
    while start >= 0 and (raw[start] & 0xC0) == 0x80:
        start -= 1
    if start < 0:
        return ""
    lead = raw[start]
    if lead < 0x80:
        need = 1
    elif lead < 0xE0:
        need = 2
    elif lead < 0xF0:
        need = 3
    elif lead < 0xF8:
        need = 4
    else:
        need = 1
    if start + need > end:
        end = start
    return raw[:end].decode("utf-8")


def _truncate_text(text: str, max_bytes: Optional[int], max_tokens: Optional[int], encoder) -> str:
    """Keep the first ``max_tokens * 4`` code points, then a UTF-8 byte cap.

    A Python ``str`` slice never splits a code point or a surrogate pair.
    ``truncate_utf8`` then drops an incomplete trailing character.
    """
    del encoder
    out = text
    if max_tokens and count_tokens(out) > max_tokens:
        out = out[: max_tokens * 4]
    if max_bytes:
        out = truncate_utf8(out, max_bytes)
    return out


def _utf8_text_or_none(sample: bytes) -> Optional[str]:
    """Decode ``sample``, allowing only an incomplete trailing sequence of <= 3 bytes.

    ``None`` means the sample is binary: a NUL, or a byte sequence that is not
    valid UTF-8 aside from that trailing cut.
    """
    if b"\x00" in sample:
        return None
    try:
        return sample.decode("utf-8")
    except UnicodeDecodeError as exc:
        if "unexpected end of data" not in exc.reason:
            return None
        tail = len(sample) - exc.start
        if tail < 1 or tail > 3:
            return None
        try:
            return sample[: exc.start].decode("utf-8")
        except UnicodeDecodeError:
            return None


def is_binary_content(content) -> bool:
    """True when the payload is not text.

    The whole payload is validated as UTF-8. An incomplete trailing sequence
    of at most 3 bytes keeps the valid prefix and is still text, at any
    length (``b"a\\xc3"`` is ``"a"``). A NUL or any other invalid byte is
    binary, and so is a non-empty buffer that decodes to empty text. The
    first 8192 bytes are also checked for control-character density. A
    leading BOM is text.
    """
    if isinstance(content, str):
        if "\x00" in content:
            return True
        raw = content.encode("utf-8")
    elif isinstance(content, (bytes, bytearray)):
        raw = bytes(content)
    else:
        return False
    return _bytes_are_binary(raw)


def _bytes_are_binary(raw: bytes) -> bool:
    if b"\x00" in raw:
        return True
    window = raw[:8192]
    text = _utf8_text_or_none(window)
    if text is None:
        return True
    if window and text == "":
        return True
    if _text_looks_binary(text):
        return True
    if len(raw) <= 8192:
        return False
    # An incomplete trailing sequence of at most 3 bytes keeps the prefix.
    # Any other invalid byte, including one past the probe window, is binary.
    rest = _utf8_text_or_none(raw)
    if rest is None or rest == "":
        return True
    return False


def _text_looks_binary(sample: str) -> bool:
    if not sample:
        return False
    if "\x00" in sample:
        return True
    controls = sum(1 for ch in sample if ord(ch) < 32 and ch not in "\t\n\r\f")
    return controls / len(sample) > 0.30


def _coerce_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, (bytes, bytearray)):
        raw = bytes(content)
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return raw.decode("utf-8", errors="replace")
    raise TypeError(f"file content must be str or bytes, got {type(content).__name__}")


def _decode_utf8_text(raw: bytes) -> Optional[str]:
    """Decode UTF-8, keeping a leading BOM (U+FEFF).

    ``utf-8-sig`` is not used. An incomplete trailing sequence of at most
    3 bytes is dropped and the valid prefix is kept, at any length. Any
    other invalid byte returns ``None`` so the caller takes the binary path.
    """
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return _utf8_text_or_none(raw)


def _prepare_content(content) -> tuple[bool, str]:
    """Return ``(is_binary, text)``.

    Valid UTF-8 bytes are decoded to text, including a leading U+FEFF, and
    are never replaced with an empty string. A truncated trailing sequence
    keeps the valid prefix. Any other invalid UTF-8, or a NUL byte, takes
    the binary path. Callers that include a binary file pass the original
    bytes through instead of this text.
    """
    if isinstance(content, str):
        return is_binary_content(content), content
    if isinstance(content, (bytes, bytearray)):
        raw = bytes(content)
        if is_binary_content(raw):
            return True, ""
        text = _decode_utf8_text(raw)
        if text is None or (raw and text == ""):
            return True, ""
        return False, text
    raise TypeError(f"file content must be str or bytes, got {type(content).__name__}")


class _EnvelopeError(Exception):
    """The completion payload had no usable message content."""


def _content_text(content):
    """Message content must already be a string.

    A list such as ``['no']`` is not joined or passed through ``str``. That
    would become the cacheable word ``no``. Non-string content fails open.
    """
    if content is None:
        return ""
    if not isinstance(content, str):
        raise _EnvelopeError("message content is not text")
    return content


def _usage_and_text(response):
    """Read the first choice's message content.

    Missing choices, an empty choice list, a missing message or content
    field, and a non-JSON body raise :class:`_EnvelopeError`. Callers treat
    that as a failed-open decision and do not cache it.
    """
    payload = response
    if isinstance(response, (bytes, bytearray)):
        try:
            payload = bytes(response).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise _EnvelopeError(f"non-JSON response: {exc}") from exc
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise _EnvelopeError(f"non-JSON response: {exc}") from exc

    if isinstance(payload, dict):
        if "choices" not in payload:
            raise _EnvelopeError("missing choices")
        choices = payload.get("choices")
        if not isinstance(choices, list) or len(choices) == 0:
            raise _EnvelopeError("missing or empty choices")
        message = choices[0].get("message") if isinstance(choices[0], dict) else None
        if not isinstance(message, dict) or "content" not in message:
            raise _EnvelopeError("missing message content")
        check_finish_reason(choices[0].get("finish_reason"), message)
        content = _content_text(message.get("content"))
        prompt, completion, total = token_counts(payload.get("usage"))
        return content, prompt, completion, total

    choices = getattr(payload, "choices", None)
    if choices is None:
        raise _EnvelopeError("missing choices")
    try:
        if len(choices) == 0:
            raise _EnvelopeError("missing or empty choices")
        message = choices[0].message
    except _EnvelopeError:
        raise
    except (AttributeError, IndexError, TypeError) as exc:
        raise _EnvelopeError("missing message content") from exc
    if message is None or not hasattr(message, "content"):
        raise _EnvelopeError("missing message content")
    check_finish_reason(getattr(choices[0], "finish_reason", None), message)
    content = _content_text(message.content)
    prompt, completion, total = token_counts(getattr(payload, "usage", None))
    return content, prompt, completion, total


def _decision_from_record(path: str, record: dict, cached: bool) -> RelevanceDecision:
    return RelevanceDecision(
        path=path,
        decision=record["decision"],
        reason=record.get("reason") or "",
        raw=record.get("raw"),
        tokens=int(record.get("tokens") or 0),
        prompt_tokens=int(record.get("prompt_tokens") or 0),
        completion_tokens=int(record.get("completion_tokens") or 0),
        cached=cached,
        skipped_reason=record.get("skipped_reason"),
        error=record.get("error"),
        failed_open=bool(record.get("failed_open")),
        cache_key=record.get("cache_key"),
        probability=record.get("probability"),
    )


def _skip_decision(path: str, decision: str, skipped_reason: str, reason: str) -> RelevanceDecision:
    return RelevanceDecision(
        path=path,
        decision=decision,
        reason=reason,
        raw=None,
        tokens=0,
        cached=False,
        skipped_reason=skipped_reason,
        error=None,
    )


def _build_user_prompt(task: str, paths, body: str, note: Optional[str]) -> str:
    if isinstance(paths, str):
        paths = [paths]
    label = "File path" if len(paths) == 1 else "File paths"
    parts = [f"Task:\n{task}", f"{label}:\n" + "\n".join(paths)]
    if note:
        parts.append(note)
    parts.append(f"File contents:\n{body}")
    parts.append("Is this file relevant to the task? yes/no")
    return "\n\n".join(parts)


def _relevance_messages(model, task, paths, body, note):
    user_prompt = _build_user_prompt(task, paths, body, note)
    user_content = model_user_prompt(model, _SYSTEM_PROMPT, user_prompt)
    return [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    ]


# CamelCase names accepted by JS ``filterRelevant``. Most invert
# ``SNAKE_CASE_OPTIONS`` in 255BITS/patchling ``src/filter.js`` at ad02203
# (PR #7). ``sleep`` has no camelCase form. ``onDecision`` has no
# ``filter_relevant`` parameter. ``retry_base_ms``
# is a second snake_case spelling of ``retryBaseMs``; the Python parameter
# is ``retry_backoff``.
#
# JS ``retries`` counts extra attempts (total = retries + 1). ``retryBaseMs``
# is the millisecond base of an exponential wait,
# ``min(base * 2**attempt, 30000)``, with no jitter. Python ``max_attempts``
# is the total, and ``retry_backoff`` is that base in seconds
# (``sleep(retry_backoff * 2**attempt)``), with no jitter and no cap.
CAMEL_CASE_OPTIONS = {
    "apiKey": "use api_key",
    "baseUrl": "use base_url",
    "maxBytes": "use max_bytes",
    "maxTokens": "use max_tokens",
    "onOversize": "use on_oversize",
    "onBinary": "use on_binary",
    "maxOutputTokens": "use max_output_tokens",
    "ignore": (
        "use skip_patterns (case-insensitive globs on the full relative path, "
        "not a regex or a substring; ** crosses directories and * does not; "
        "a sequence replaces DEFAULT_SKIP_PATTERNS and does not extend it; "
        "None applies the defaults; "
        "[] or () classifies every path, same as JS ignore=[] or ignore=false; "
        "JS ignore=null also classifies every path, while Python None does not)"
    ),
    "retries": "retries=N (extra attempts) -> max_attempts=N+1 (total attempts)",
    "retryBaseMs": (
        "retryBaseMs=M (milliseconds, base delay) -> "
        "retry_backoff=M/1000 (seconds, base delay)"
    ),
    "callLlm": "use call_llm",
    "onDecision": "not supported in Python filter_relevant",
    "reasoningEffort": "use reasoning_effort",
}


def _reject_unknown_options(kwargs):
    """Reject JS camelCase options, then any other unexpected keyword.

    CamelCase keys are reported together, with the Python spelling, before
    any model call. Other unexpected keywords keep Python's usual message.
    """
    wrong = [key for key in kwargs if key in CAMEL_CASE_OPTIONS]
    if wrong:
        fixes = "; ".join(f"{key}: {CAMEL_CASE_OPTIONS[key]}" for key in wrong)
        raise TypeError(f"filter_relevant options are snake_case in Python. {fixes}")
    if kwargs:
        key = next(iter(kwargs))
        raise TypeError(f"filter_relevant() got an unexpected keyword argument {key!r}")


def filter_relevant(
    files: dict,
    task: str,
    model: Optional[str] = None,
    concurrency: int = DEFAULT_CONCURRENCY,
    cache=None,
    *,
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
    api: str = "chat",
    threshold: Optional[float] = None,
    max_bytes: Optional[int] = DEFAULT_MAX_BYTES,
    max_tokens: Optional[int] = DEFAULT_MAX_TOKENS,
    on_oversize: str = "truncate",
    on_binary: str = "exclude",
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
    reasoning_effort=_AUTO_EFFORT,
    skip_patterns=None,
    keep_paths: Optional[Iterable[str]] = None,
    budget_exclusions: Optional[Iterable[str]] = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    retry_backoff: float = DEFAULT_RETRY_BACKOFF,
    sleep: Optional[Callable[[float], None]] = None,
    call_llm: Optional[Callable] = None,
    timeout: Optional[float] = None,
    **kwargs,
):
    """Ask a cheap model which files are relevant to ``task``.

    Set ``api="decisions"`` for a direct OpenAI relevance predicate on GPT-6
    Luna. It takes an explicit key or OPENAI_API_KEY, never a NanoGPT key.
    Keep files with probability >= threshold. Refusals and invalid answers
    are included and never cached. Chat remains the default.

    ``timeout`` is the provider request timeout in seconds for each attempt.
    ``reasoning_effort`` defaults to ``"none"`` for Hy4 Flash and MiMo 2.6 Flash and Pro,
    ``"low"`` otherwise. Pass ``None`` to omit it.

    Parallel to JS ``filterRelevant(files, task, { model, concurrency, cache })``.
    ``files`` is a ``{path: content}`` map (str or bytes). Returns a
    :class:`FilterRelevantResult` whose ``files`` map keeps positive answers,
    uncertain results and files included by policy, in input order. Review
    ``failed_open`` before generation. The ``decisions`` list has one
    :class:`RelevanceDecision` per input file.
    ``keep_paths`` reserves exact input paths without querying the model or
    consulting their score cache. Missing paths and conflicts with exclusion
    policies raise ``ValueError`` before any request.
    ``budget_exclusions`` lists exact optional paths the caller knows cannot
    fit. Local policies take precedence. Otherwise the file is excluded
    without consulting the model or cache.
    HTTP 401, 402 and 403 stop new requests and set ``rejected_status``.
    Unchecked files stay in the result as uncertain and are never cached.

    ``cache`` is a :class:`RelevanceCache`, a filesystem path (memory plus that
    file), ``None`` (a fresh in-memory cache for this call), or ``False``
    (disabled). The cache key hashes prompt version, model, output-token
    limit, the effort actually sent, the task, the file path, the mode, the
    preview note, and the exact body sent. Clear yes/no answers are cached
    under that effective key. Later lookups try the configured effort first,
    then the empty effort if that setting was rejected. Empty answers,
    malformed answers, and errors are never cached. A cache read error is
    a miss and the model is called. A cache write error is logged and
    ignored. A response with missing choices, an
    empty choice list, a missing message, non-string message content, or a
    non-JSON body fails that file open and is not cached. When the default
    client retries without ``reasoning_effort``, the decision is stored under
    the empty effort.

    Binary files and files over ``max_bytes`` / ``max_tokens`` are not sent in
    full. A truncated UTF-8 tail keeps the valid prefix. Any other invalid
    UTF-8 is binary. Ignored paths are excluded before their bytes are
    decoded. ``on_binary="include"`` keeps the original bytes. ``on_binary`` and
    ``on_oversize`` are ``include`` (keep, no model
    call), ``exclude`` (drop, no model call), or ``truncate`` (ask the model
    about a truncated or redacted preview). Pass ``None`` for ``max_bytes`` or
    ``max_tokens`` to disable that limit. ``skip_patterns`` defaults to
    lockfiles and minified bundles; pass an empty sequence to disable that.
    Credentials resolve the same way as the rest of the library: explicit
    ``api_key`` / ``base_url``, then ``PATCHLING_LLM_API_KEY`` and
    ``PATCHLING_LLM_BASE_URL`` (including ``set_env`` overrides).

    JavaScript camelCase options (``onBinary``, ``maxBytes``, ``ignore``,
    ``retries``, ``retryBaseMs``, and every other key of
    ``CAMEL_CASE_OPTIONS``) raise ``TypeError`` before any model call.
    ``retries=N`` (extra attempts) is ``max_attempts=N+1`` (total attempts).
    ``retryBaseMs=M`` (milliseconds, base delay) is
    ``retry_backoff=M/1000`` (seconds, base delay). ``ignore`` is
    ``skip_patterns``: a sequence replaces the defaults and does not extend
    them, ``None`` applies the defaults, and ``[]`` or ``()`` classifies
    every path (JS ``[]``, ``false``, and ``null``). ``onDecision`` is
    not supported. Any other unknown keyword still raises ``TypeError``.
    """
    _reject_unknown_options(kwargs)
    batch = _prepare_filter(
        files, task, model, concurrency, cache, api_key, base_url, max_bytes, max_tokens,
        on_oversize, on_binary, max_output_tokens, skip_patterns, max_attempts, retry_backoff, timeout,
        reasoning_effort=reasoning_effort, call_llm=call_llm, api=api, threshold=threshold, keep_paths=keep_paths,
        budget_exclusions=budget_exclusions,
    )
    if api == "decisions" and call_llm is None:
        transport = _decisions.transport(batch.api_key)
    elif call_llm is None:
        from .core import call_llm as default_call_llm
        # The relevance query owns the entire retry budget.
        transport = nullcontext(partial(_call_compatible, default_call_llm, max_retries=0))
    else:
        transport = nullcontext(call_llm)
    if sleep is None:
        sleep = time.sleep

    def run(query):
        while True:
            if batch.rejected_status:
                return batch.unchecked(query)
            try:
                response = _call_compatible(complete, **query.request)
                return query.decisions(response)
            except Exception as exc:
                if batch.rejected(exc) or not query.retry(exc):
                    return query.failure(exc)
                if query.delay is not None:
                    sleep(query.delay)

    try:
        if batch.queries:
            with transport as complete, ThreadPoolExecutor(max_workers=batch.workers) as pool:
                for decisions in pool.map(run, batch.queries):
                    batch.record(decisions)
    finally:
        batch.flush()
    return batch.result()


async def afilter_relevant(
    files: dict,
    task: str,
    model: Optional[str] = None,
    concurrency: int = DEFAULT_CONCURRENCY,
    cache=None,
    *,
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
    api: str = "chat",
    threshold: Optional[float] = None,
    max_bytes: Optional[int] = DEFAULT_MAX_BYTES,
    max_tokens: Optional[int] = DEFAULT_MAX_TOKENS,
    on_oversize: str = "truncate",
    on_binary: str = "exclude",
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
    reasoning_effort=_AUTO_EFFORT,
    skip_patterns=None,
    keep_paths: Optional[Iterable[str]] = None,
    budget_exclusions: Optional[Iterable[str]] = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    retry_backoff: float = DEFAULT_RETRY_BACKOFF,
    sleep: Optional[Callable[[float], Awaitable[None]]] = None,
    call_llm: Optional[Callable] = None,
    timeout: Optional[float] = None,
    **kwargs,
) -> FilterRelevantResult:
    """Filter files concurrently with the same effort settings as ``filter_relevant``.

    Injected call_llm and sleep hooks are awaitable.
    """
    from ._completion import run_concurrently
    from .core import _async_completion

    _reject_unknown_options(kwargs)
    batch = await asyncio.to_thread(
        _prepare_filter, files, task, model, concurrency, cache, api_key, base_url, max_bytes,
        max_tokens, on_oversize, on_binary, max_output_tokens, skip_patterns, max_attempts, retry_backoff, timeout,
        reasoning_effort=reasoning_effort, call_llm=call_llm, api=api, threshold=threshold, keep_paths=keep_paths,
        budget_exclusions=budget_exclusions,
    )
    if sleep is None:
        sleep = asyncio.sleep

    async def run(query):
        while True:
            if batch.rejected_status:
                batch.record(batch.unchecked(query))
                return
            try:
                response = await _call_compatible(complete, **query.request)
                decisions = query.decisions(response)
            except Exception as exc:
                if batch.rejected(exc) or not query.retry(exc):
                    batch.record(query.failure(exc))
                    return
                if query.delay is not None:
                    await sleep(query.delay)
            else:
                batch.record(decisions)
                return

    try:
        if batch.queries:
            if call_llm is not None:
                transport = nullcontext(call_llm)
            elif api == "decisions":
                transport = _decisions.async_transport(batch.api_key)
            else:
                transport = _async_completion(batch.api_key, batch.base_url)
            async with transport as complete:
                await run_concurrently(batch.queries, run, batch.workers)
    finally:
        await asyncio.to_thread(batch.flush)
    return batch.result()


@dataclass
class _FilterBatch:
    paths: list
    normalized: dict
    by_path: dict
    queries: list
    model: str
    workers: int
    cache: Optional[RelevanceCache]
    api_key: Optional[str]
    base_url: str
    rejected_status: Optional[int] = None

    def rejected(self, exc):
        status = _http_status(exc)
        if status in (401, 402, 403):
            self.rejected_status = status
        return self.rejected_status is not None

    def unchecked(self, query):
        return query.failure(RuntimeError(
            f"Not sent. The provider rejected this batch (HTTP {self.rejected_status})."
        ))

    def record(self, decisions):
        self.by_path.update((decision.path, decision) for decision in decisions)

    def result(self):
        decisions = [self.by_path[path] for path in self.paths]
        included = {d.path: self.normalized[d.path] for d in decisions if d.decision == "yes"}
        return FilterRelevantResult(files=included, decisions=decisions, model=self.model,
                                    rejected_status=self.rejected_status)

    def flush(self):
        if self.cache is not None:
            try:
                self.cache.flush()
            except Exception as exc:
                _log.warning("relevance cache write failed: %s", exc)


def _prepare_filter(
    files, task, model, concurrency, cache, api_key, base_url, max_bytes, max_tokens,
    on_oversize, on_binary, max_output_tokens, skip_patterns, max_attempts, retry_backoff, timeout,
    *, reasoning_effort, call_llm, api="chat", threshold=None, keep_paths=None, budget_exclusions=None,
):
    if not isinstance(files, dict):
        raise TypeError("files must be a dict of path -> content")

    def exact_paths(name, paths):
        if isinstance(paths, (str, bytes)):
            raise TypeError(f"{name} must be a collection of paths, not a single string")
        values = frozenset(() if paths is None else paths)
        for path in values:
            if not isinstance(path, str) or path not in files:
                raise ValueError(f"{name} requires an exact input path: {path!r}")
        return values

    keep = exact_paths("keep_paths", keep_paths)
    excluded = exact_paths("budget_exclusions", budget_exclusions)
    if keep & excluded:
        raise ValueError("keep_paths and budget_exclusions must be disjoint")
    if not isinstance(task, str) or task.strip() == "":
        raise ValueError("task is required")
    concurrency = int(concurrency)
    if concurrency < 1:
        raise ValueError("concurrency must be >= 1")
    on_oversize = _check_policy("on_oversize", on_oversize)
    on_binary = _check_policy("on_binary", on_binary)
    given_key = api_key

    from .core import _OPENAI_MODEL, _OPENAI_URL, _uses_anthropic_messages, resolve_api_key, resolve_base_url

    if api not in ("chat", "decisions"):
        raise ValueError("api must be 'chat' or 'decisions'")
    if api == "decisions":
        if base_url is not None and base_url.rstrip("/") != _OPENAI_URL:
            raise ValueError("The Decisions API requires the direct OpenAI endpoint.")
        if model is not None and model != _OPENAI_MODEL:
            raise ValueError(f"The Decisions API requires {_OPENAI_MODEL}.")
        if reasoning_effort not in (_AUTO_EFFORT, None) or max_output_tokens != DEFAULT_MAX_OUTPUT_TOKENS:
            raise ValueError("Decisions does not accept reasoning_effort or max_output_tokens.")
        if threshold is None:
            threshold = _decisions.DEFAULT_THRESHOLD
        if not _decisions.valid_probability(threshold):
            raise ValueError("threshold must be between 0 and 1")
        model, base_url = _OPENAI_MODEL, _OPENAI_URL
        if api_key is None:
            api_key = os.environ.get("OPENAI_API_KEY")
        output_budget, effort = 0, None
    else:
        if threshold is not None:
            raise ValueError("threshold requires api='decisions'")
        model = _resolve_model(model)
        output_budget = output_token_budget(model, max_output_tokens)
        effort = _resolve_effort(model, reasoning_effort)
        api_key = resolve_api_key(api_key)
        base_url = resolve_base_url(base_url)
    cache_obj = _resolve_cache(cache)
    patterns = DEFAULT_SKIP_PATTERNS if skip_patterns is None else tuple(skip_patterns)

    # The native Anthropic transport and some narrow callbacks omit this
    # OpenAI option. Compute the lookup key for the request they actually send.
    if call_llm is None:
        if _uses_anthropic_messages(base_url):
            effort = None
    elif "reasoning_effort" not in _compatible_options(call_llm, reasoning_effort=effort):
        effort = None

    by_path: dict[str, RelevanceDecision] = {}
    # Binary includes keep the caller's object. Decoding would replace or drop
    # the invalid byte and the bytes that follow it.
    normalized = {}
    # Group files that share a cache key so each distinct body is sent once.
    groups: dict[str, list] = {}
    pending = partial(_pending_item, prompt_version=_decisions.PROMPT_VERSION if api == "decisions" else PROMPT_VERSION)

    def schedule(path, body, note, skipped, mode):
        # Only files that passed the local policies reach this point. A pin
        # belongs to this run and must never overwrite a cached model vote.
        if path in keep:
            by_path[path] = _skip_decision(path, "yes", "kept", "included without a relevance request")
            return
        if path in excluded:
            by_path[path] = _skip_decision(path, "no", "budget", "full source exceeds remaining byte budget")
            return
        item = pending(path, body, note, skipped, mode, task, model, output_budget, effort)
        groups.setdefault(item["key"], []).append(item)

    for path, content in files.items():
        if path_is_skipped(path, patterns):
            by_path[path] = _skip_decision(
                path,
                "no",
                "ignored",
                "skipped lockfile or generated file",
            )
            continue
        binary, text = _prepare_content(content)
        normalized[path] = content if binary else text
        if binary:
            if on_binary == "truncate":
                note = (
                    "Note: this file is binary. Its bytes are not shown; "
                    "judge relevance from the path and this note."
                )
                body = f"[binary file, {len(content) if isinstance(content, (bytes, bytearray)) else len(text.encode('utf-8'))} bytes, contents omitted]"
                schedule(path, body, note, "truncated", "binary")
            else:
                decision = "yes" if on_binary == "include" else "no"
                verb = "included" if decision == "yes" else "excluded"
                by_path[path] = _skip_decision(
                    path,
                    decision,
                    "binary",
                    f"binary file; {verb} without a model call",
                )
            continue

        n_bytes = len(text.encode("utf-8"))
        n_tokens = count_tokens(text)
        over_bytes = bool(max_bytes) and n_bytes > max_bytes
        over_tokens = bool(max_tokens) and n_tokens > max_tokens
        if over_bytes or over_tokens:
            if on_oversize == "truncate":
                body = _truncate_text(text, max_bytes, max_tokens, None)
                note = (
                    "Note: this file was truncated to fit the relevance check "
                    f"({n_bytes} bytes, {n_tokens} tokens). Judge from the portion shown."
                )
                schedule(path, body, note, "truncated", "truncated")
            else:
                decision = "yes" if on_oversize == "include" else "no"
                verb = "included" if decision == "yes" else "excluded"
                by_path[path] = _skip_decision(
                    path,
                    decision,
                    "oversize",
                    (
                        f"over size threshold ({n_bytes} bytes, {n_tokens} tokens); "
                        f"{verb} without a model call"
                    ),
                )
            continue

        schedule(path, text, None, None, "full")

    for path in keep:
        if by_path[path].decision == "no":
            raise ValueError(f"keep_paths cannot override {by_path[path].skipped_reason} exclusion: {path}")

    def _safe_get(key: str):
        if cache_obj is None:
            return None
        try:
            return cache_obj.get(key)
        except Exception as exc:
            # A read failure is a cache miss. The model is called normally.
            _log.warning("relevance cache read failed for %s: %s", key, exc)
            return None

    def _reusable(hit) -> bool:
        if not hit or hit.get("decision") not in ("yes", "no"):
            return False
        if hit.get("error") or hit.get("failed_open"):
            return False
        reason = hit.get("reason") or ""
        if reason.startswith("malformed answer") or reason.startswith("error; included by default"):
            return False
        if reason.startswith("ambiguous answer"):
            return False
        return True

    def _lookup(sample):
        hit = _safe_get(sample["key"])
        if _reusable(hit):
            if api == "decisions":
                if not _decisions.valid_probability(hit.get("probability")):
                    return None, None
                hit = {**hit, **_decisions.verdict(hit["probability"], threshold)}
            return sample["key"], hit
        if effort:
            # A deliberate omission must not shadow an explicit override.
            fallback = _safe_get(sample["key_omitted"])
            if _reusable(fallback) and fallback.get("rejected_effort") == effort:
                return sample["key_omitted"], fallback
        return None, None

    queries = []
    max_attempts = max(1, int(max_attempts))
    for items in groups.values():
        sample = items[0]
        hit_key, hit = _lookup(sample)
        if hit is not None:
            for item in items:
                path = item["path"]
                by_path[path] = _decision_from_record(path, {**hit, "cache_key": hit_key}, cached=True)
            continue
        if api == "decisions":
            request = _decisions.request(task, sample, model)
        else:
            messages = _relevance_messages(model, task, [item["path"] for item in items], sample["body"], sample["note"])
            request = dict(
                # A key from the environment is for the built-in client only.
                api_key=api_key if call_llm is None else given_key, base_url=base_url, model=model, messages=messages,
                max_tokens=output_budget, temperature=0.0, budget_tokens=None, reasoning_effort=effort,
            )
        if timeout is not None:
            request["timeout"] = timeout
        queries.append(_RelevanceQuery(items, request, cache_obj, max_attempts, retry_backoff, threshold=threshold))
    if queries and not (api_key or "").strip():
        if api == "decisions":
            raise ValueError("Set OPENAI_API_KEY or pass api_key for Decisions.")
        raise RuntimeError(
            "PATCHLING_LLM_API_KEY is required for the relevance filter. "
            "Set it in the environment or pass api_key=."
        )

    return _FilterBatch(list(files), normalized, by_path, queries, model, min(concurrency, len(queries)),
                        cache_obj, api_key, base_url)


@dataclass
class _RelevanceQuery:
    """A cache miss and the retry state for its one in-flight classification."""
    items: list
    request: dict
    cache: Optional[RelevanceCache]
    max_attempts: int
    retry_backoff: float
    attempt: int = 1
    delay: Optional[float] = None
    threshold: Optional[float] = None

    def retry(self, exc):
        if self.request.get("reasoning_effort") and _reasoning_effort_rejected(exc):
            self.request["reasoning_effort"] = None
            self.delay = None
            return True
        if self.attempt >= self.max_attempts or not is_transient_error(exc):
            return False
        self.delay = self.retry_backoff * (2 ** (self.attempt - 1))
        self.attempt += 1
        return True

    def failure(self, exc):
        if isinstance(exc, _EnvelopeError):
            error = f"malformed response: {exc}"
        else:
            error = f"{type(exc).__name__}: {exc}"
        return self.records("yes", f"error; included by default: {error}", error=error)

    def decisions(self, response):
        from .core import effort_sent_for

        if self.threshold is not None:
            usage = response.get("usage") if isinstance(response, dict) else None
            prompt, completion, total = token_counts(usage)
            counts = dict(prompt_tokens=prompt, completion_tokens=completion, tokens=total)
            value = _decisions.probability(response)
            if value is None:
                return self.records("yes", "Invalid or refused predicate, included by default",
                                    error="invalid relevance predicate", **counts)
            return self.records(**_decisions.verdict(value, self.threshold), **counts)

        try:
            raw, prompt, completion, total = _usage_and_text(response)
        except (_EnvelopeError, IncompleteCompletionError) as exc:
            return self.failure(exc)
        parsed, cleaned = parse_relevance_answer(raw)
        usage = dict(raw=raw, prompt_tokens=prompt, completion_tokens=completion, tokens=total)
        if not (cleaned or "").strip():
            return self.records("yes", "error; included by default: empty answer", error="empty answer", **usage)
        if parsed is None:
            return self.records("yes", f"malformed answer; included by default: {cleaned}",
                                error="malformed answer", **usage)

        # A legacy SDK may have retried without the requested reasoning effort.
        effort = effort_sent_for(response)
        if effort is None:
            effort = self.request["reasoning_effort"]
        return self.records(parsed, cleaned, omit_effort=not effort, **usage)

    def records(
        self, decision, reason, *, error=None, omit_effort=False, raw=None, probability=None,
        prompt_tokens=0, completion_tokens=0, tokens=0,
    ):
        sample = self.items[0]
        key = sample["key_omitted"] if omit_effort else sample["key"]
        record = dict(
            decision=decision, reason=reason, raw=raw, tokens=tokens,
            prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
            skipped_reason=sample["skipped_reason"], error=error,
            failed_open=error is not None, cache_key=key,
        )
        if probability is not None:
            record["probability"] = probability
        if error is None and self.cache is not None:
            if omit_effort and sample["effort"]:
                record["rejected_effort"] = sample["effort"]
            try:
                self.cache.put(key, record)
            except Exception as exc:
                _log.warning("relevance cache write failed for %s: %s", sample["path"], exc)
        return [_decision_from_record(item["path"], record, cached=False) for item in self.items]


def _pending_item(path, body, note, skipped_reason, mode, task, model, max_output_tokens, effort,
                  *, prompt_version=PROMPT_VERSION):
    note_text = "" if note is None else str(note)
    common = dict(
        model=model,
        task=task,
        content=body,
        path=path,
        max_output_tokens=max_output_tokens,
        prompt_version=prompt_version,
        mode=mode,
        note=note_text,
    )
    return {
        "path": path,
        "body": body,
        "note": note,
        "skipped_reason": skipped_reason,
        "mode": mode,
        "effort": effort,
        "key": RelevanceCache.make_key(**common, effort=effort),
        "key_omitted": RelevanceCache.make_key(**common, effort=""),
    }


def format_filter_summary(result: FilterRelevantResult, verbose: bool = False) -> str:
    """One-screen summary of a filter pass. Per-file lines when ``verbose``."""
    total = len(result.decisions)
    kept = len(result.files)
    failed_open_count = len(result.failed_open)
    noun = "file" if total == 1 else "files"
    line = f"Relevance filter ({result.model}): kept {kept}/{total} {noun}"
    reused = sum(d.cached for d in result.decisions)
    live = [d for d in result.decisions if not d.cached and d.skipped_reason in (None, "truncated")]
    if not live:
        line += ", no model requests"
    elif not result.billed_tokens:
        line += ", token count unavailable"
    else:
        line += f", {result.billed_tokens} tokens reported"
        if any(not d.tokens for d in live):
            line += " (partial count)"
    if failed_open_count:
        line += f", {failed_open_count} failed open"
    lines = [line]
    if reused:
        lines.append(f"Reused {reused} cached {'decision' if reused == 1 else 'decisions'}.")
    for decision in result.decisions:
        if decision.error or decision.failed_open:
            lines.append(
                f"  failed open {decision.path}: {decision.error or decision.reason} (included by default)"
            )
        elif verbose:
            flags = []
            if decision.cached:
                flags.append("cached")
            if decision.skipped_reason:
                flags.append(decision.skipped_reason)
            suffix = f" ({', '.join(flags)})" if flags else ""
            lines.append(f"  {decision.decision:3} {decision.path}{suffix}")
        elif decision.skipped_reason and decision.decision == "no":
            lines.append(f"  skip  {decision.path} ({decision.skipped_reason})")
    return "\n".join(lines)


def dump_decisions(result: FilterRelevantResult, path: os.PathLike | str) -> None:
    """Write the filter result as JSON so callers can inspect every decision."""
    destination = os.fspath(path)
    directory = os.path.dirname(os.path.abspath(destination))
    if directory:
        os.makedirs(directory, exist_ok=True)
    with open(destination, "w", encoding="utf-8") as handle:
        json.dump(result.to_dict(), handle, indent=2)
        handle.write("\n")


bind_exports(__name__)
