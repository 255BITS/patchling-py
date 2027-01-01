#!/usr/bin/env python3
from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from functools import cache, partial
import asyncio
from contextlib import asynccontextmanager
from http.client import HTTPException
from pathlib import Path
from types import SimpleNamespace
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlparse
import subprocess
import hashlib
import logging
import math
import re
import tempfile
import time
import os
import json
import sys
import argparse
import pkgutil
import contextvars
from pkgutil import get_data
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
import shlex
import shutil
import base64
import mimetypes
import weakref
import warnings

from ._diagnostics import cli_diagnostics, diagnostic_logger
from . import _apply_options, _background, _claude, _completion
from ._errors import PatchError
from ._hunks import check_groups, check_sections, check_targets, plan_section, reason_code
from ._journal import Refusal
from ._lazy import bind_exports, lazy_names
from ._partial import apply_partial
from ._completion import IncompleteCompletionError
from .editblocks import is_parsed_edit_block, read_edit_blocks, replay_edit_blocks
from .applydiff import (
    apply_edit_files,
    check_arguments,
    check_contents,
    check_memory_path,
    is_deletion_patch,
    _check_file_operation,
    _file_operation,
    _apply_unified,
    apply_diff,
    extract_diff_blocks,
    parse_diff_per_file,
    _disk_targets,
    _has_hunk,
    _has_rows,
    _parse_groups,
    _patch_groups,
    _ProjectFiles,
    apply_drifted,
    apply_exact,
    llm_output_respects_diff,
    output_collapsed,
    write_files,
)
from .prompts import APPLY_REGION_PROMPT, APPLY_REMINDER, APPLY_SYSTEM_PROMPT, DIFF_TOOL_PROMPT, model_user_prompt
from .repair_window import arepair_with_windows, removes_final_newline, repair_with_windows
from .env import DEFAULT_BASE_URL, DEFAULT_MODEL, get_env
from .relevance import DEFAULT_FILTER_MODEL, RelevanceCache, _http_status, count_tokens

if TYPE_CHECKING:
    import httpx
    import requests
    from ai_agent_toolbox import Toolbox, XMLParser
    from openai import APITimeoutError, AsyncOpenAI, OpenAI
    from pathspec import GitIgnoreSpec

__getattr__ = _lazy = lazy_names(globals(), {
    "APITimeoutError": "openai:APITimeoutError",
    "AsyncOpenAI": "openai:AsyncOpenAI",
    "GitIgnoreSpec": "pathspec:GitIgnoreSpec",
    "OpenAI": "openai:OpenAI",
    "Toolbox": "ai_agent_toolbox:Toolbox",
    "XMLParser": "ai_agent_toolbox:XMLParser",
    "httpx": "httpx",
    "requests": "requests",
})

logger = logging.getLogger(__name__)
VERBOSE = False
_DEFAULT_APPLY_CONCURRENCY = 8
_DIFF_INSTRUCTION = 'Output a full unified git diff into a "```diff" block.'
diff_context = contextvars.ContextVar('diffcontent', default=[])

def create_diff_toolbox():
    toolbox = _lazy("Toolbox")()
    diff_context.set([])
    
    def diff(content: str):
        diff_context.set(diff_context.get()+[content])
        return content

    toolbox.add_tool(
        name="diff",
        fn=diff,
        args={
            "content": {
                "type": "string",
                "description": "Complete diff."
            }
        },
        description=DIFF_TOOL_PROMPT,
    )
    return toolbox

def create_think_toolbox():
    toolbox = _lazy("Toolbox")()
    
    def think(content: str):
        log = diagnostic_logger(logger)
        log.debug("Swallowed thoughts %s", content)

    toolbox.add_tool(
        name="think",
        fn=think,
        args={
            "content": {
                "type": "string"
            }
        },
        description="Just output the diff content. Not a datastructure."
    )
    return toolbox

def color_code_diff(diff_text: str) -> str:
    """
    Color code lines in a diff. Lines beginning with '-' in red, and
    lines beginning with '+' in green.
    """
    red = "\033[31m"
    green = "\033[32m"
    reset = "\033[0m"

    colorized_lines = []
    for line in diff_text.split('\n'):
        if line.startswith('-'):
            colorized_lines.append(f"{red}{line}{reset}")
        elif line.startswith('+'):
            colorized_lines.append(f"{green}{line}{reset}")
        else:
            colorized_lines.append(line)

    return '\n'.join(colorized_lines)


def _input_path(name: str | Path, *, file: bool = False) -> Path:
    """Remove parent components before matching ignores or naming prompt files."""
    path = Path(name).absolute()
    if ".." not in path.parts:
        return path
    # abspath/relpath collapse '..' even when its predecessor is a symlink.
    # Compare the directory on disk. Keep the named leaf so that disk
    # validation can still reject symbolic links as write targets.
    directory = path.parent if file else path
    shorter = Path(os.path.abspath(directory))
    if not directory.is_dir():
        raise ValueError(f"Input directory not found: {directory}")
    if not shorter.is_dir() or not directory.samefile(shorter):
        direct = directory.resolve() / path.name if file else directory.resolve()
        raise ValueError(f"A directory link changes what '..' selects in {str(path)!r}. "
                         f"Use the direct path {str(direct)!r} instead.")
    return shorter / path.name if file else shorter


def load_project_files(project_dir: str | Path, cwd: str | Path, *, exclude_paths=()) -> list[tuple[str, str]]:
    """Scan UTF-8 files using the ignore rules in cwd, independent of the process cwd.

    Return absolute paths in reproducible order. Directory traversal skips symlinks
    so it cannot silently include an unrelated tree or follow a cycle.
    Excluded paths are files or whole directories, relative to the process cwd
    unless absolute. Skip them before reading, even if an ignore rule includes them.
    """
    if not os.fspath(project_dir).strip() or not os.fspath(cwd).strip():
        raise ValueError("Specify a project directory and ignore root. Use '.' for the current directory.")
    log = diagnostic_logger(logger)
    root, base = _input_path(project_dir), _input_path(cwd)
    if isinstance(exclude_paths, (str, os.PathLike)):
        exclude_paths = [exclude_paths]
    excluded = {Path(path).resolve() for path in exclude_paths}
    if excluded and any(root.resolve().is_relative_to(path) for path in excluded):
        return []
    patterns = [".*", "diff.patch", "diff-[0-9].patch", "diff-[0-9][0-9].patch", "prompt.txt",
                "*.pdf", "*.docx", "*.orig", "*.rej", "*.diff"]
    for name in (".gitignore", ".gptignore"):
        source = base / name
        if source.is_file():
            patterns.extend(source.read_text(encoding="utf-8").splitlines())
    rules = _lazy("GitIgnoreSpec").from_lines(patterns)
    if not root.is_relative_to(base):
        base = root

    def scan(directory):
        # Checkpoints can contain complete input and staged files. Keep them
        # out of later directory scans even when they have a visible name.
        if (directory / ".patchling-recovery").is_file():
            return
        for item in sorted(directory.iterdir()):
            if item.is_symlink() or item.name == ".git" or (excluded and item.resolve() in excluded):
                continue
            is_dir = item.is_dir()
            relative = item.relative_to(base).as_posix() + ("/" if is_dir else "")
            if rules.match_file(relative):
                continue
            if is_dir:
                yield from scan(item)
            elif item.is_file():
                try:
                    content = item.read_bytes().decode("utf-8")
                except UnicodeDecodeError:
                    log.info("Skipping non-UTF-8 file %s", item)
                    continue
                log.debug("%s", item)
                yield str(item), content

    return list(scan(root))


def load_prepend_file(file):
    with open(file, 'r', encoding='utf-8') as f:
        return f.read()

def domain_for_url(base_url):
    parsed = urlparse(base_url)
    if parsed.netloc:
        if parsed.username:
            domain = parsed.hostname
            if parsed.port:
                domain += f":{parsed.port}"
        else:
            domain = parsed.netloc
    else:
        domain = base_url
    return domain

def _convert_openai_message_to_anthropic(message):
    if not isinstance(message.get("content"), list):
        return message

    converted_content = []
    for block in message["content"]:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            converted_content.append({"type": "text", "text": block.get("text", "")})
        elif block.get("type") == "image_url":
            url = block.get("image_url", {}).get("url", "")
            if url.startswith("data:") and ";base64," in url:
                header, data = url.split(",", 1)
                media_type = header.split(":", 1)[1].split(";", 1)[0]
                converted_content.append({
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": media_type,
                        "data": data,
                    },
                })
        else:
            converted_content.append(block)

    return {**message, "content": converted_content}


def resolve_api_key(api_key: str | None = None) -> str | None:
    """Use the environment only when the caller omitted the key."""
    return get_env("PATCHLING_LLM_API_KEY") if api_key is None else api_key


class _MissingProviderKeyError(ValueError):
    """Allows adapters to explain missing configuration without quoting provider errors."""


def _provider_key(api_key, *, repair=False):
    # Passing None to the OpenAI SDK can reuse an unrelated OPENAI_API_KEY
    # for the configured provider. Check only at the real transport boundary.
    if not api_key or not api_key.strip():
        message = "Set PATCHLING_LLM_API_KEY or pass api_key before sending a model request."
        if repair:
            message += " For the apply CLI, set PATCHLING_SMARTAPPLY_API_KEY or try --local-only."
        raise _MissingProviderKeyError(message)
    return api_key.strip()


def resolve_base_url(base_url: str | None = None) -> str:
    """Prefer an explicit URL, then ``PATCHLING_LLM_BASE_URL``, then ``DEFAULT_BASE_URL``."""
    return base_url or get_env("PATCHLING_LLM_BASE_URL", DEFAULT_BASE_URL) or DEFAULT_BASE_URL


def resolve_model(model: str | None = None) -> str:
    """Prefer an explicit model, then ``PATCHLING_MODEL``, then ``DEFAULT_MODEL``."""
    return model or get_env("PATCHLING_MODEL", DEFAULT_MODEL) or DEFAULT_MODEL


_OPENAI_URL = "https://api.openai.com/v1"
_OPENAI_MODEL = "gpt-6-luna"


def openai_options(*, api_key: str | None = None, model: str = _OPENAI_MODEL,
                   reasoning_effort: str | None = None) -> dict[str, str]:
    """Opt into direct OpenAI for one operation. The result contains a secret."""
    key = os.environ.get("OPENAI_API_KEY") if api_key is None else api_key
    if not key or not key.strip():
        raise ValueError("Set OPENAI_API_KEY or pass api_key for direct OpenAI requests.")
    if not model.strip():
        raise ValueError("Expected an OpenAI model ID.")
    opts = dict(api_key=key.strip(), base_url=_OPENAI_URL, model=model.strip())
    if reasoning_effort is not None:
        opts["reasoning_effort"] = reasoning_effort
    return opts


def _uses_anthropic_messages(base_url):
    """Select the direct endpoint by origin, never by a substring in a proxy URL."""
    parsed = urlparse(base_url)
    return (parsed.scheme == "https" and parsed.hostname == "api.anthropic.com"
            and parsed.port in (None, 443))


def _anthropic_request(api_key, model, messages, max_tokens, temperature, budget_tokens, timeout):
    headers = {
        "x-api-key": api_key,
        "Content-Type": "application/json",
        "anthropic-version": "2023-06-01"
    }

    # Extract system message if present
    system_message = None
    filtered_messages = []

    for message in messages:
        if message["role"] == "system":
            system_message = message["content"]
        else:
            filtered_messages.append(message)

    # Prepare request data
    filtered_messages = [_convert_openai_message_to_anthropic(m) for m in filtered_messages]
    data = {
        "model": model,
        "messages": filtered_messages,
        "max_tokens": 32000 if max_tokens is None else max_tokens,
        "temperature": temperature
    }

    # Add system message as top-level parameter if found
    if system_message:
        data["system"] = system_message

    if budget_tokens:
        data["temperature"] = 1
        data["thinking"] = {"budget_tokens": budget_tokens, "type": "enabled"}
    request = dict(headers=headers, json=data)
    if timeout is not None:
        request["timeout"] = timeout
    return request


def _anthropic_response(response_data):
    if 'error' in response_data:
        raise RuntimeError(f"Error from Anthropic API: {response_data['error']}")
    stop_reason = response_data.get("stop_reason")
    if stop_reason in ("max_tokens", "model_context_window_exceeded", "pause_turn", "refusal", "tool_use"):
        raise IncompleteCompletionError(
            f"LLM completion was incomplete (stop_reason: {stop_reason}).", response=response_data
        )

    # Get content from the response
    if not isinstance(response_data.get("content"), list):
        raise ValueError("Anthropic returned no content blocks.")
    thinking_items = [item["thinking"] for item in response_data["content"] if item["type"] == "thinking"]
    text_items = [item["text"] for item in response_data["content"] if item["type"] == "text"]
    if not text_items:
        raise ValueError("No 'text' type found in response content")
    text_content = "".join(text_items)
    if thinking_items:
        wrapped_thinking = f"<think>{''.join(thinking_items)}</think>"
        message_content = wrapped_thinking + "\n" + text_content
    else:
        message_content = text_content

    # Extract token usage information
    usage = response_data.get("usage") or {}
    input_tokens = usage.get("input_tokens", 0)
    output_tokens = usage.get("output_tokens", 0)
    total_tokens = input_tokens + output_tokens

    usage = SimpleNamespace(prompt_tokens=input_tokens, completion_tokens=output_tokens, total_tokens=total_tokens)
    return _completion.completion(message_content, usage, stop_reason)


def _chat_request(model, messages, max_tokens, temperature, reasoning_effort=None, on_token=None, timeout=None,
                  *, base_url):
    # Preserve the wire format for NanoGPT and other compatible endpoints.
    endpoint = urlparse(base_url)
    gpt6 = (endpoint.scheme == "https" and endpoint.hostname == "api.openai.com"
            and endpoint.port in (None, 443) and re.match(r"^gpt-6(?:[.-]|$)", model))
    request = {"model": model, "messages": messages}
    if not gpt6:
        request["temperature"] = temperature
    if timeout is not None:
        request["timeout"] = timeout
    # extra_body also works on SDKs predating these keyword arguments.
    extra = {}
    if max_tokens is not None:
        if gpt6:
            extra["max_completion_tokens"] = max_tokens
        else:
            request["max_tokens"] = max_tokens
    if on_token is not None:
        request["stream"] = True
        extra["stream_options"] = {"include_usage": True}
    if extra:
        request["extra_body"] = extra
    if reasoning_effort is not None and not isinstance(reasoning_effort, str):
        raise TypeError("reasoning_effort must be a string or None")
    if reasoning_effort:
        request["reasoning_effort"] = reasoning_effort
    return request


def _checked_chat_response(response, request, reasoning_effort):
    choices = _completion.field(response, "choices")
    if choices:
        _completion.check_finish_reason(_completion.field(choices[0], "finish_reason"),
                                        _completion.field(choices[0], "message"), response=response)
    if reasoning_effort:
        note_effort_sent(response, request.get("reasoning_effort", ""))
    return response


def call_llm(
    api_key: str | None,
    base_url: str,
    model: str,
    messages: list[dict[str, Any]],
    max_tokens: int | None,
    temperature: float,
    budget_tokens: int | None = None,
    reasoning_effort: str | None = None,
    *,
    timeout: float | None = None,
    on_token: Callable[[str], None] | None = None,
    max_retries: int = 3,
    _single_request: bool = False,
) -> Any:
    """Request one chat completion. `PATCHLING_LLM_API_KEY` is used if `api_key` is None."""
    api_key = _provider_key(resolve_api_key(api_key))
    if _uses_anthropic_messages(base_url):
        request = _anthropic_request(api_key, model, messages, max_tokens, temperature, budget_tokens, timeout)

        def send():
            response = _lazy("requests").post("https://api.anthropic.com/v1/messages", **request)
            response.raise_for_status()
            return response

        response = _completion.request_with_backoff(send, max_retries)
        return _anthropic_response(response.json())

    client = _lazy("OpenAI")(api_key=api_key, base_url=base_url, max_retries=0)
    request = _chat_request(model, messages, max_tokens, temperature, reasoning_effort, on_token, timeout, base_url=base_url)

    def send():
        return client.chat.completions.create(**request)

    try:
        response = _completion.request_with_backoff(send, max_retries)
    except TypeError as exc:
        if _single_request or "reasoning_effort" not in request or not _provider_rejected_reasoning_effort(exc):
            raise
        del request["reasoning_effort"]
        response = _completion.request_with_backoff(send, max_retries)

    if on_token is not None:
        response = _completion.consume_stream(response, on_token)
    return _checked_chat_response(response, request, reasoning_effort)


@asynccontextmanager
async def _async_completion(api_key, base_url, max_retries=0):
    """Open one transport for a generation or relevance-filter operation."""
    api_key = _provider_key(api_key)
    if _uses_anthropic_messages(base_url):
        httpx = await asyncio.to_thread(_lazy, "httpx")
        async with httpx.AsyncClient(timeout=None) as client:
            async def complete(model, messages, max_tokens, temperature, budget_tokens=None,
                               reasoning_effort=None, on_token=None, timeout=None):
                request = _anthropic_request(api_key, model, messages, max_tokens, temperature, budget_tokens, timeout)

                async def send():
                    response = await client.post("https://api.anthropic.com/v1/messages", **request)
                    return response.raise_for_status()

                response = await _completion.arequest_with_backoff(send, max_retries)
                return _anthropic_response(response.json())

            yield complete
    else:
        client_class = await asyncio.to_thread(_lazy, "AsyncOpenAI")
        async with client_class(api_key=api_key, base_url=base_url, max_retries=0) as client:
            async def complete(model, messages, max_tokens, temperature, budget_tokens=None,
                               reasoning_effort=None, on_token=None, timeout=None):
                request = _chat_request(model, messages, max_tokens, temperature, reasoning_effort, on_token, timeout, base_url=base_url)

                async def send():
                    return await client.chat.completions.create(**request)

                try:
                    response = await _completion.arequest_with_backoff(send, max_retries)
                except TypeError as exc:
                    if "reasoning_effort" not in request or not _provider_rejected_reasoning_effort(exc):
                        raise
                    del request["reasoning_effort"]
                    response = await _completion.arequest_with_backoff(send, max_retries)
                if on_token is not None:
                    response = await _completion.aconsume_stream(response, on_token)
                return _checked_chat_response(response, request, reasoning_effort)

            yield complete


# Responses are not always able to grow an attribute (some SDK models are
# slotted). The weak map covers ordinary objects; the attribute covers the rest.
_effort_sent_for_response: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def note_effort_sent(response: Any, effort: str | None) -> None:
    """Record the ``reasoning_effort`` value actually sent for ``response``.

    ``""`` means the parameter was omitted after the client rejected it.
    """
    value = "" if not effort else str(effort)
    try:
        _effort_sent_for_response[response] = value
    except TypeError:
        pass
    try:
        object.__setattr__(response, "_patchling_effort_sent", value)
    except (AttributeError, TypeError):
        pass


def effort_sent_for(response: Any):
    """Effort recorded by :func:`note_effort_sent`, or ``None`` if unrecorded."""
    if response is None:
        return None
    recorded = None
    try:
        recorded = _effort_sent_for_response.get(response)
    except TypeError:
        recorded = None
    if recorded is None:
        recorded = getattr(response, "_patchling_effort_sent", None)
    return recorded


def _provider_rejected_reasoning_effort(exc: BaseException) -> bool:
    """True when the error says ``reasoning_effort`` itself is unsupported."""
    text = str(exc).lower()
    if "reasoning_effort" not in text and "reasoning effort" not in text:
        return False
    return any(
        marker in text
        for marker in (
            "unsupported",
            "not supported",
            "unexpected keyword",
            "invalid",
            "unknown parameter",
            "unrecognized",
        )
    )


@cache
def _get_token_encoding():
    """Cache the encoding or the offline fallback for this process."""
    try:
        import tiktoken

        return tiktoken.get_encoding("o200k_base")
    except (ImportError, OSError, ValueError):
        return None


def _count_prompt_tokens(text: str) -> int:
    encoding = _get_token_encoding()
    if encoding is None:
        return count_tokens(text)
    return len(encoding.encode_ordinary(text))


def call_llm_for_diff(
    system_prompt: str,
    user_prompt: str,
    files_content: str,
    model: str,
    temperature: float = 1.0,
    max_tokens: int | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    budget_tokens: int | None = None,
    images: list[dict[str, str]] | None = None,
    *,
    reasoning_effort: str | None = None,
    timeout: float | None = None,
    on_token: Callable[[str], None] | None = None,
    on_usage: Callable[[dict[str, int]], None] | None = None,
    call_llm: Callable[..., Any] | None = None,
    _cli_logger: logging.Logger | None = None,
    _cli_cache: dict[str, int] | None = None,
) -> tuple[str, str, int, int, int]:
    if call_llm is None:
        from .core import call_llm
        api_key = resolve_api_key(api_key)  # Only for the built-in client.

    start_time = time.monotonic()
    base_url = resolve_base_url(base_url)
    request = _diff_request(system_prompt, user_prompt, files_content, model, base_url, images,
                            temperature, max_tokens, budget_tokens, on_token, timeout, _cli_logger,
                            reasoning_effort=reasoning_effort)
    response = call_llm(api_key=api_key, base_url=base_url, **request)
    return _parse_diff_response(response, start_time, on_usage, _cli_logger, _cli_cache)


def _diff_prompts(system_prompt, user_prompt, model):
    """Share the exact text instructions between a CLI preview and a request."""
    system_prompt += "\n" + DIFF_TOOL_PROMPT
    return system_prompt, model_user_prompt(model, system_prompt, user_prompt)


def _diff_request(system_prompt, user_prompt, files_content, model, base_url, images,
                  temperature, max_tokens, budget_tokens, on_token, timeout, _cli_logger=None,
                  *, reasoning_effort=None):
    log = _cli_logger or logger
    green, blue, reset = ("\033[92m", "\033[94m", "\033[0m") if _cli_logger else ("", "", "")

    system_prompt, user_prompt = _diff_prompts(system_prompt, user_prompt, model)

    user_content = user_prompt + "\n" + files_content
    if images:
        content_blocks = [{"type": "text", "text": user_content}]
        for image in images:
            data_url = f"data:{image['media_type']};base64,{image['data']}"
            content_blocks.append({"type": "image_url", "image_url": {"url": data_url}})
        user_content = content_blocks

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_content},
    ]

    if log.isEnabledFor(logging.DEBUG):
        log.debug("%sUsing %s%s", green, model, reset)
        log.debug("%sSYSTEM PROMPT%s\n%s", green, reset, system_prompt)
        log.debug("%sUSER PROMPT%s\n%s + %d tokens of file content", green, reset, user_prompt, _count_prompt_tokens(files_content))
    elif log.isEnabledFor(logging.INFO):
        input_content = system_prompt + "\n" + user_prompt + "\n" + files_content
        token_count = _count_prompt_tokens(input_content)
        log.info("Requesting a diff from %s%s%s at %s%s%s with about %d text tokens...",
                 green, model, reset, blue, domain_for_url(base_url), reset, token_count)

    request = dict(model=model, messages=messages, max_tokens=max_tokens,
                   budget_tokens=budget_tokens, temperature=temperature)
    if reasoning_effort is not None:
        request["reasoning_effort"] = reasoning_effort
    if timeout is not None:
        request["timeout"] = timeout
    if on_token is not None:
        request["on_token"] = on_token
    return request


def _parse_diff_response(response, start_time, on_usage, _cli_logger=None, _cli_cache=None):
    log = _cli_logger or logger
    full_response = _completion.assistant_text(response).strip()
    if log.isEnabledFor(logging.DEBUG):
        log.debug("Debug: Raw LLM Response\n---\n%s\n---", full_response)
    usage = _completion.field(response, "usage")
    prompt_tokens, completion_tokens, total_tokens = _completion.token_counts(
        usage, pricing=_completion.field(response, "x_nanogpt_pricing")
    )
    if _cli_cache is not None:
        _cli_cache.update(_completion.prompt_cache_counts(usage, prompt_tokens))

    minutes, seconds = divmod(int(time.monotonic() - start_time), 60)
    time_str = f"{minutes}m {seconds}s" if minutes else f"{seconds}s"
    # A complete reply may still be prose, or contain an unusable proposal.
    log.info("Generation reply received in %s.", time_str)

    full_response, reasoning = swallow_reasoning(full_response)
    if reasoning:
        log.debug("Swallowed reasoning %s", reasoning)

    # Toolbox 1.x no longer exports MarkdownParser. Use the same fence
    # extractor as our appliers, preserving block order and newline handling.
    diff_response = extract_diff_blocks(full_response)

    if on_usage is not None:
        on_usage(dict(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens, total_tokens=total_tokens))
    return full_response, "\n".join(diff_response), prompt_tokens, completion_tokens, total_tokens

# New API functions
_FILTER_LIMIT_UNSET = object()


def build_environment(
    files_dict: dict[str, str],
    *,
    filter_relevant: bool = False,
    task: str | None = None,
    filter_model: str | None = None,
    concurrency: int = 8,
    cache=None,
    decisions: list | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    max_bytes=_FILTER_LIMIT_UNSET,
    max_tokens=_FILTER_LIMIT_UNSET,
    on_oversize: str = "truncate",
    on_binary: str = "exclude",
    skip_patterns=None,
    token_budget: int | None = 128_000,
    on_over_budget: Literal["warn", "error"] = "warn",
    on_token_estimate: Callable[[int], None] | None = None,
) -> str:
    """Rebuild environment string from file dictionary.

    Pass ``filter_relevant=True`` with ``task`` to drop files a cheap model
    marks irrelevant before the environment is serialized (the same opt-in as
    the ``--filter-relevant`` CLI flag). ``decisions``, when a list, receives
    one relevance decision per input file. Keyword-only arguments keep
    existing ``build_environment(files)`` callers working.

    ``max_bytes=None`` / ``max_tokens=None`` disable that limit. Omit them to
    use the filter's defaults. ``skip_patterns=()`` sends lockfiles and
    generated files; omit it to skip those by default.

    ``on_token_estimate`` receives the estimated tokens in the serialized
    string. Above ``token_budget`` (default 128,000, None disables), warn or
    raise ValueError when ``on_over_budget="error"``.
    """
    if token_budget is not None and (
        isinstance(token_budget, bool) or not isinstance(token_budget, int) or token_budget < 0
    ):
        raise ValueError("token_budget must be a non-negative integer or None")
    if on_over_budget not in ("warn", "error"):
        raise ValueError('on_over_budget must be "warn" or "error"')
    if on_token_estimate is not None and not callable(on_token_estimate):
        raise TypeError("on_token_estimate must be callable")
    if filter_relevant:
        if not task:
            raise ValueError("task is required when filter_relevant=True")
        from .relevance import filter_relevant as _filter_relevant

        options = dict(
            model=filter_model,
            concurrency=concurrency,
            cache=cache,
            api_key=api_key,
            base_url=base_url,
            on_oversize=on_oversize,
            on_binary=on_binary,
        )
        if skip_patterns is not None:
            options["skip_patterns"] = skip_patterns
        if max_bytes is not _FILTER_LIMIT_UNSET:
            options["max_bytes"] = max_bytes
        if max_tokens is not _FILTER_LIMIT_UNSET:
            options["max_tokens"] = max_tokens
        result = _filter_relevant(files_dict, task, **options)
        if decisions is not None:
            decisions.extend(result.decisions)
        files_dict = result.files

    env = []
    for path, content in files_dict.items():
        env.append(f"File: {path}")
        env.append("Content:")
        env.append(content)
    environment = '\n'.join(env)
    if token_budget is not None or on_token_estimate is not None:
        estimated_tokens = count_tokens(environment)
        if on_token_estimate is not None:
            on_token_estimate(estimated_tokens)
        if token_budget is not None and estimated_tokens > token_budget:
            message = (
                f"Environment is estimated at {estimated_tokens} tokens, exceeding the budget "
                f"of {token_budget}. Use filter_relevant to select files for the task."
            )
            if on_over_budget == "error":
                raise ValueError(message)
            warnings.warn(message, UserWarning, stacklevel=2)
    return environment

def load_images(image_paths):
    images = []
    for image_path in image_paths or []:
        media_type, _ = mimetypes.guess_type(image_path)
        media_type = media_type or "image/png"
        with open(image_path, "rb") as f:
            encoded = base64.b64encode(f.read()).decode("utf-8")
        images.append({"media_type": media_type, "data": encoded, "path": image_path})
    return images

def generate_diff(
    environment: str,
    goal: str,
    model: str | None = None,
    temperature: float = 1.0,
    max_tokens: int | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    prepend: str | None = None,
    anthropic_budget_tokens: int | str | None = None,
    images: list[str] | None = None,
    *,
    reasoning_effort: str | None = None,
    timeout: float | None = None,
    on_token: Callable[[str], None] | None = None,
    on_usage: Callable[[dict[str, int]], None] | None = None,
    call_llm: Callable[..., Any] | None = None,
    openai_background: Mapping[str, Any] | None = None,
) -> str:
    """Generate a git diff, with an optional provider request timeout in seconds.

    reasoning_effort controls generation only, for example "xhigh" on GPT-6.3 Astra.
    prepend is instruction text for the system prompt. An existing local file
    path is accepted with a DeprecationWarning for one release. HTTP(S) URLs
    are literal text. openai_background submits one direct OpenAI proposal and polls
    it. Its on_accepted function gets the private response ID before the first poll.
    """
    if openai_background is not None:
        call_llm = _background.transport(openai_background, api_key=api_key, base_url=base_url, model=model,
                                         timeout=timeout, call_llm=call_llm, on_token=on_token)
    prepend, encoded_images, legacy_file = _generation_files(prepend, images)
    system_prompt, model, budget = _generation_inputs(model, prepend, anthropic_budget_tokens, legacy_file)
    _, diff_text, _, _, _ = call_llm_for_diff(
        system_prompt, goal, environment, model, temperature=temperature, max_tokens=max_tokens,
        api_key=api_key, base_url=base_url, budget_tokens=budget, images=encoded_images,
        reasoning_effort=reasoning_effort, timeout=timeout, on_usage=on_usage, on_token=on_token, call_llm=call_llm,
    )
    return diff_text


def _generation_files(prepend, images):
    legacy_file = bool(prepend and not prepend.lower().startswith(("http://", "https://")) and os.path.isfile(prepend))
    if legacy_file:
        prepend = load_prepend_file(prepend)
    return prepend, load_images(images), legacy_file


def _generation_inputs(model, prepend, anthropic_budget_tokens, legacy_file):
    if model is None:
        model = resolve_model(None)
        # Use ANTHROPIC_BUDGET_TOKENS env var if set and no cli override provided
        if anthropic_budget_tokens is None:
            anthropic_budget_tokens = get_env("ANTHROPIC_BUDGET_TOKENS")

    if legacy_file:
        warnings.warn(
            "Passing a file path to generate_diff(prepend=...) is deprecated and will be "
            "removed after one release. Read the file and pass its instruction text instead.",
            DeprecationWarning,
            stacklevel=3,
        )

    prefix = prepend + "\n" if prepend else ""
    system_prompt = prefix + _DIFF_INSTRUCTION

    budget = int(anthropic_budget_tokens) if anthropic_budget_tokens is not None else None
    return system_prompt, model, budget


async def agenerate_diff(
    environment: str,
    goal: str,
    model: str | None = None,
    temperature: float = 1.0,
    max_tokens: int | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    prepend: str | None = None,
    anthropic_budget_tokens: int | str | None = None,
    images: list[str] | None = None,
    *,
    reasoning_effort: str | None = None,
    timeout: float | None = None,
    on_token: Callable[[str], None] | None = None,
    on_usage: Callable[[dict[str, int]], None] | None = None,
    call_llm: Callable[..., Awaitable[Any]] | None = None,
) -> str:
    """Generate a unified diff with asynchronous model I/O."""
    prepend, encoded_images, legacy_file = await asyncio.to_thread(_generation_files, prepend, images)
    system_prompt, model, budget = _generation_inputs(model, prepend, anthropic_budget_tokens, legacy_file)
    start_time = time.monotonic()
    base_url = resolve_base_url(base_url)
    request = await asyncio.to_thread(
        _diff_request, system_prompt, goal, environment, model, base_url,
        encoded_images, temperature, max_tokens, budget, on_token, timeout,
        reasoning_effort=reasoning_effort,
    )
    if call_llm is None:
        async with _async_completion(resolve_api_key(api_key), base_url, max_retries=3) as complete:
            response = await complete(**request)
    else:
        response = await call_llm(api_key=api_key, base_url=base_url, **request)
    return _parse_diff_response(response, start_time, on_usage)[1]


class SmartApplyError(Exception):
    """Raised when a diff cannot be applied without corrupting the file.

    Provider failures (timeouts, HTTP 402, authentication) propagate as the
    original API exception. This error is for an LLM rewrite that would change
    lines other than the diff's additions and deletions.

    A patch refused locally also has the `code` and `path` of a PatchError.
    Both are None for a rejected model reply.
    """

    def __init__(self, message="", code: str | None = None, path: str | None = None):
        super().__init__(message)
        self.code = code
        self.path = path


class _RejectedRepair(SmartApplyError):
    """A model reply failed validation before the file could be written."""

    def __init__(self, message, reason="intent_mismatch"):
        super().__init__(message)
        self.reason = reason


def _reply_problem(exc):
    """The recorded reason for a reply that was rejected or cut short."""
    return exc.reason if isinstance(exc, _RejectedRepair) else exc.code


def sized_max_tokens(original_content, file_diff):
    """Budget completion tokens from the input size.

    NanoGPT reserves balance for the full max_tokens request. A flat 30000 on
    every parallel per-file smartapply call returns 402 when the file is
    small. The completion is a rewrite of that file, so the budget tracks the
    file plus the diff, with a small cushion for a fence or a short preamble.
    """
    file_tokens = _count_prompt_tokens(original_content or "")
    diff_tokens = _count_prompt_tokens(file_diff or "")
    return max(256, file_tokens + diff_tokens + 128)


def _merge_budget(original_content, file_diff, base_url):
    """Leave Claude room to think, since its limit covers more than the reply."""
    thinking = _claude.REPAIR_THINKING_TOKENS if resolve_base_url(base_url) == _claude.URL else 0
    return sized_max_tokens(original_content, file_diff) + thinking


@dataclass
class SmartApplyFileResult:
    """Outcome for one parsed path, with an error message on failure.

    `code` is the PatchError code if the patch was refused without a model.
    """

    path: str
    status: Literal["clean", "adapted", "llm", "deleted", "failed"]
    error: str | None = None
    code: str | None = None


@dataclass
class SmartApplyDetailedResult:
    """Updated file contents and per-file outcomes in diff order."""

    files: dict[str, str]
    results: list[SmartApplyFileResult]


def smartapply(
    diff_text: str,
    files: Mapping[str, str],
    model: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    max_tokens: int | None = None,
    *,
    reasoning_effort: str | None = None,
    timeout: float | None = None,
    concurrency: int = _DEFAULT_APPLY_CONCURRENCY,
    anchored_context: bool = False,
    local_only: bool = False,
) -> dict[str, str]:
    """Apply unified diffs or path-labelled Aider edit blocks to file contents.
    
    Key features:
    - Handles file creations, modifications, and deletions
    - Applies clean hunks deterministically before calling the LLM
    - Maintains idempotency - reapplying same diff produces same result
    - Sends each located failing hunk with up to 60 surrounding lines per side
    - Uses the whole file if a hunk location is uncertain
    - Validates the assembled model edits against the original diff
    - Returns new files dictionary without modifying input

    Args:
        diff_text: Unified diff string compatible with git apply
        files: Dictionary of {file_path: content} to modify
        model: LLM to use for conflict resolution (default: DEFAULT_MODEL)
        reasoning_effort: Optional effort for model-assisted repairs only
        api_key: Optional API key override
        timeout: Provider request timeout in seconds for each file
        concurrency: Maximum files processed at once (default 8)
        anchored_context: Try unique comment gaps and complete postimages locally
        local_only: Never ask a model. Refuse an edit that no local step can place
        base_url: Optional API base URL override

    Returns:
        New dictionary with updated file contents. Deleted files are omitted.

    Raises:
        APIError: If LLM API calls fail (timeouts, HTTP 402, auth). The
            original exception propagates; it is not swallowed and the
            original file is not returned in its place.
        SmartApplyError: If the model returns an empty or drastically
            shorter file (unless the diff deletes that file), or rewrites
            lines outside the diff's additions and deletions. Validation
            failure ends the call immediately, even for a replayable diff.

    Example:
        >>> original = {"file.py": "def old():\n    pass"}
        >>> diff = '''diff --git a/file.py b/file.py
        ... --- a/file.py
        ... +++ b/file.py
        ... @@ -1,2 +1,2 @@
        ... -def old():
        ... +def new():'''
        >>> updated = smartapply(diff, original)
        >>> print(updated["file.py"])
        def new():
            pass
    """
    return _run_smartapply(
        diff_text, files, model, api_key, base_url, max_tokens,
        concurrency=concurrency, timeout=timeout, reasoning_effort=reasoning_effort, raise_errors=True,
        anchored_context=anchored_context, local_only=local_only,
    ).files


def smartapply_detailed(
    diff_text: str,
    files: Mapping[str, str],
    model: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    max_tokens: int | None = None,
    *,
    reasoning_effort: str | None = None,
    timeout: float | None = None,
    concurrency: int = _DEFAULT_APPLY_CONCURRENCY,
    anchored_context: bool = False,
    local_only: bool = False,
) -> SmartApplyDetailedResult:
    """Apply every parsed file and return its outcome in diff order.

    Failed files retain their original contents. A failed creation stays absent.
    """
    return _run_smartapply(
        diff_text, files, model, api_key, base_url, max_tokens,
        concurrency=concurrency, timeout=timeout, reasoning_effort=reasoning_effort, raise_errors=False,
        anchored_context=anchored_context, local_only=local_only,
    )


class _RepairSkipped(SmartApplyError):
    """No repair was tried, because another one failed."""


@dataclass
class _RepairBatch:
    """Stop new provider calls across files, repeated sections and excerpts."""

    reason: str | None = None

    def failed(self, exc, *, stop_on_error=False):
        status = _http_status(exc)
        if status in (401, 402, 403):
            self.reason = f"Repair skipped after a provider rejection (HTTP {status})."
        elif stop_on_error:
            self.reason = "Repair skipped because another file failed."

    def check(self):
        if self.reason:
            raise _RepairSkipped(self.reason)


def _needs_model(path, original, patch):
    """Why no local step can place a patch. The report on its first refused hunk says most."""
    hunks = apply_partial(patch, {path: original or ""}).hunks
    hunk = next((hunk for hunk in hunks if hunk.code in ("no_match", "ambiguous")), None)
    what = f"hunk {hunk.index}" if hunk else "an edit"
    return SmartApplyError(f"{path}: cannot place {what} without a model." + (f" {hunk.message}" if hunk else ""),
                           hunk.code if hunk else "no_match", path)


def _run_smartapply(
    diff_text: str,
    files: Mapping[str, str],
    model: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    max_tokens: int | None = None,
    *,
    concurrency: int,
    timeout: float | None,
    reasoning_effort: str | None,
    raise_errors: bool,
    anchored_context: bool,
    local_only: bool,
) -> SmartApplyDetailedResult:
    _validate_apply_concurrency(concurrency)
    check_arguments("smartapply", diff_text, files)
    if model is None:
        model = resolve_model(None)
    parsed_diffs = _smartapply_patches(diff_text, files, anchored_context, check=raise_errors)
    if raise_errors:
        # Do not spend a model call on a proposal that cannot succeed.
        for path, _ in parsed_diffs:
            _check_smartapply_path(path, files)

    # Copy so a failure cannot hand back a half-mutated caller dict, and so
    # the input is left alone as the docstring promises.
    result = dict(files)
    originals = {path: result.get(path) for path, _patch in parsed_diffs}
    outcomes: dict[str, SmartApplyFileResult] = {}
    errors = []
    lock = Lock()
    batch = _RepairBatch()

    def apply_file(path, original, patch):
        _check_smartapply_path(path, files)
        if anchored_context and not raise_errors:  # Otherwise every file was checked above.
            _check_anchored([(path, [patch])], check_sections)
        local = _smart_match(path, original, patch, anchored_context)
        if local is not None:
            return local
        if local_only:
            raise _needs_model(path, original, patch)
        updated = _model_repair(
            path, original or "", patch, model, batch=batch, api_key=api_key, base_url=base_url,
            max_tokens=max_tokens, timeout=timeout, reasoning_effort=reasoning_effort,
        )
        return "llm", updated

    def process_file(index, file_patch):
        path, sections = file_patch
        try:
            status, content = "clean", originals[path]
            if anchored_context and not raise_errors:
                _check_anchored([file_patch], check_targets, files)
            for patch in sections:
                step, content = apply_file(path, content, patch)
                if step in ("llm", "deleted") or status in ("clean", "deleted"):
                    status = step
            with lock:
                _record_applied_file(result, path, status, content)
                outcomes[path] = SmartApplyFileResult(path, status)
        except Exception as exc:
            with lock:
                if raise_errors:
                    errors.append((index, exc))
                else:
                    code = exc.code if isinstance(exc, SmartApplyError) else None
                    outcomes[path] = SmartApplyFileResult(path, "failed", str(exc), code)
                batch.failed(exc, stop_on_error=raise_errors)

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        list(pool.map(process_file, range(len(parsed_diffs)), parsed_diffs))

    if errors:
        # Report the first file of the patch, whichever thread was faster.
        raise min(errors, key=lambda error: (isinstance(error[1], _RepairSkipped), error[0]))[1]
    return SmartApplyDetailedResult(result, [outcomes[path] for path, _ in parsed_diffs])


def _validate_apply_concurrency(concurrency):
    if isinstance(concurrency, bool) or not isinstance(concurrency, int) or concurrency < 1:
        raise ValueError("concurrency must be a positive integer")


def _check_anchored(groups, check, *args):
    try:
        check(groups, *args)
    except PatchError as exc:
        raise SmartApplyError(str(exc), exc.code, exc.path) from exc


def _smartapply_patches(diff_text, files, anchored_context, *, check=True):
    try:
        parsed_diffs = _parse_groups(diff_text, anchored_context, files)
    except PatchError as exc:
        raise SmartApplyError(str(exc), exc.code, exc.path) from exc
    check_contents(parsed_diffs, files)
    if anchored_context and check:
        _check_anchored(parsed_diffs, check_groups, files)
    if not parsed_diffs and read_edit_blocks(diff_text) is not None:
        raise SmartApplyError("incomplete or unlabelled edit block", "invalid_patch")
    logger.debug("%s\nSMARTAPPLY\n%s\n%s", "-" * 40, diff_text, "-" * 40)
    return parsed_diffs


def _check_smartapply_path(path, files):
    try:
        check_memory_path(path, files)
    except PatchError as exc:
        raise SmartApplyError(f"{path}: {exc}", exc.code, path) from exc


def _try_local_apply(path, original, patch, nearest=False):
    """Match without a model. `nearest` takes the nearest of several equal places if the line number names none."""
    try:
        if is_parsed_edit_block(patch):
            return "clean", replay_edit_blocks(original, read_edit_blocks(patch, single_file=True) or [])
        operation = _check_file_operation(original, patch)
        if operation is not None:
            return operation
        # Both refuse added lines that may already be there. A repair cannot tell either.
        clean = apply_exact(original, patch, nearest=nearest)
        if clean is not None:
            return "clean", clean
        adapted = apply_drifted(original or "", patch)
    except PatchError as exc:
        raise SmartApplyError(f"{path}: {exc}", exc.code, path) from exc
    return None if adapted is None else ("adapted", adapted)


def _smart_match(path, original, patch, anchored_context):
    if not anchored_context:
        return _try_local_apply(path, original, patch)
    plan = None
    if _file_operation(patch):
        try:
            operation = _check_file_operation(original, patch, anchored=True)
        except PatchError as exc:
            raise SmartApplyError(f"{path}: {exc}", exc.code, path) from exc
        if operation is not None:
            return operation
    elif not is_parsed_edit_block(patch):
        plan = plan_section(original or "", patch, path)
        if original is None and (not _has_hunk(patch) or plan.unsafe != "malformed_hunk"):
            # Additions alone can still create the file.
            if _has_rows(patch, (" ", "-")):
                raise SmartApplyError(f"{path}: Missing file", "missing_file", path)
            plan = None
        if plan and plan.unsafe:
            # Only an insertion without context is unsafe for lack of an anchor.
            code = "invalid_patch" if plan.unsafe == "no_anchor" else reason_code(plan.unsafe)
            raise SmartApplyError(f"{path}: unsafe or ambiguous hunk", code, path)
        if plan and plan.adds_below_end():
            raise SmartApplyError(f"{path}: content after the end-of-file marker", "invalid_patch", path)
    match = _try_cli_match(path, original, patch, anchored_context=True, plan=plan, edge_context=False)
    # Keep the in-memory status vocabulary unchanged.
    return ("adapted", match[1]) if match and match[0] == "anchored" else match


def _try_cli_match(path, original, patch, *, anchored_context=False, plan=None, edge_context=True, nearest=False):
    """The complete model-free part of --local-first, also used to replay a saved proposal."""
    if anchored_context and original is not None and not _file_operation(patch) and not is_parsed_edit_block(patch):
        plan = plan or plan_section(original, patch, path)
        # In particular a context-only insertion can also fit an already
        # updated file. Never let the less strict matchers duplicate it.
        postimage = any(d.record["method"] == "postimage" for d in plan.decisions)
        if plan.unsafe:
            if edge_context and not postimage and plan.can_retry_context():
                # Prove a contiguous span using the existing anchored edge
                # rules. Never retry a refused gap with changed lines alone.
                matched = _apply_unified(original, patch, exact_positions=False,
                                         edge_context=True, anchored_context=True)
                if matched is not None:
                    return "edge context", matched
            return None
        if plan.complete:
            # The nearest match can differ from the only site the plan allows.
            text = plan.replay()
            direct = apply_exact(original, patch, nearest=nearest)
            return "clean" if text == direct else "anchored", text
        if postimage and edge_context:
            return None
    operation = _try_local_apply(path, original, patch, nearest)
    if operation is None and original and edge_context:
        matched = _apply_unified(original, patch, exact_positions=False, edge_context=True,
                                 anchored_context=anchored_context)
        if matched is not None:
            return "edge context", matched
    return operation


def _record_applied_file(result, path, status, content):
    if status == "deleted":
        result.pop(path, None)
    else:
        result[path] = content


def _apply_locally(diff_text, files, anchored_context=False, local_only=False):
    result = dict(files)
    pending = []
    for path, sections in _smartapply_patches(diff_text, files, anchored_context):
        _check_smartapply_path(path, files)
        original = result.get(path)
        for index, patch in enumerate(sections):
            local = _smart_match(path, original, patch, anchored_context)
            if local is None:
                if local_only:
                    raise _needs_model(path, original, patch)
                pending.append((path, original or "", sections[index:]))
                break
            status, content = local
            original = content
        else:
            _record_applied_file(result, path, status, content)
    return result, pending


async def asmartapply(
    diff_text: str,
    files: Mapping[str, str],
    model: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    max_tokens: int | None = None,
    *,
    reasoning_effort: str | None = None,
    timeout: float | None = None,
    concurrency: int = _DEFAULT_APPLY_CONCURRENCY,
    anchored_context: bool = False,
    local_only: bool = False,
) -> dict[str, str]:
    """Apply a diff in memory, awaiting model calls for unresolved files.

    `local_only` refuses such a file instead, and makes no request.
    """
    _validate_apply_concurrency(concurrency)
    check_arguments("asmartapply", diff_text, files)
    if model is None:
        model = resolve_model(None)
    result, pending = await asyncio.to_thread(_apply_locally, diff_text, files, anchored_context, local_only)
    if not pending:
        return result

    base_url = resolve_base_url(base_url)
    # The first import takes too long for the event loop.
    client_class = await asyncio.to_thread(_lazy, "AsyncOpenAI")
    async with client_class(
        api_key=_provider_key(resolve_api_key(api_key), repair=True), base_url=base_url, max_retries=0,
    ) as client:
        async def rewrite(item):
            path, original, sections = item

            async def repair(source, diff, windowed):
                request = await asyncio.to_thread(
                    _apply_request, path, source, diff, model, None, max_tokens, timeout, windowed, base_url,
                    reasoning_effort=reasoning_effort,
                )
                start_time = time.time()
                response = await client.chat.completions.create(**request)
                text = _strip_apply_reasoning(
                    _apply_response(response, path, start_time), preserve_whitespace=True,
                )
                return _clean_repair_reply(text, source, windowed)

            for index, patch in enumerate(sections):
                # The first pending section already missed the local paths.
                local = await asyncio.to_thread(_smart_match, path, original, patch,
                                                anchored_context) if index else None
                if local is None:
                    original = original or ""
                    updated = await arepair_with_windows(original, patch, repair, strip_bad_output)
                    content = await asyncio.to_thread(_validated_rewrite, path, original, patch, updated)
                    status = "llm"
                else:
                    status, content = local
                original = content
            _record_applied_file(result, path, status, content)

        await _completion.run_concurrently(pending, rewrite, concurrency)
    return result


def _add_provider_options(parser):
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--openai', action='store_true',
                       help=f'Use OPENAI_API_KEY and {_OPENAI_URL} for all model requests. '
                            f'Default model: {_OPENAI_MODEL}. Ignores provider environment overrides.')
    group.add_argument('--anthropic', action='store_true',
                       help=f'Use CLAUDE_API_KEY or ANTHROPIC_API_KEY and {_claude.URL} for all model requests. '
                            f'Default model: {_claude.MODEL}. Ignores provider environment overrides.')


def _check_claude_options(parser, args, *, generating):
    """Name the settings Claude would reject before anything is sent."""
    efforts = [("--apply-reasoning-effort" if generating else "--reasoning-effort", args.apply_reasoning_effort)]
    if generating:
        efforts.append(("--reasoning-effort", args.reasoning_effort))
        if args.anthropic_budget_tokens is not None:
            parser.error("--anthropic uses --reasoning-effort instead of --anthropic_budget_tokens.")
        if args.temperature != 1.0:
            parser.error("--anthropic does not support --temperature.")
        if args.filter_relevant:
            parser.error("--filter-relevant does not support --anthropic. Select files by path.")
        args.model = args.model or _claude.MODEL
    for flag, effort in efforts:
        if effort is not None and effort not in _claude.EFFORTS:
            parser.error(f"{flag} with --anthropic must be one of {', '.join(_claude.EFFORTS)}.")


def _missing_provider(args, api_key):
    """Explain what a direct provider needs before its first request, or return None."""
    if getattr(args, "openai", False) and not api_key.strip():
        return "Set OPENAI_API_KEY for --openai."
    if getattr(args, "anthropic", False):
        if not api_key:
            return _claude.MISSING_KEY
        if not _claude.installed():
            return _claude.MISSING_SDK
    return None


def _generation_limit(args):
    if args.max_tokens is not None:
        return args.max_tokens
    return _claude.GENERATION_TOKENS if getattr(args, "anthropic", False) else 30000


def _add_merge_options(parser, mode):
    """The default merge never calls a model. These flags allow it."""
    parser.add_argument('--repair', action='store_true',
                        help='Match locally first, then let a model repair each edit that does not fit. This can send '
                             'surrounding source or the whole file to a paid provider.')
    mode.add_argument('--local-first', action='store_true', help='The earlier name for --repair.')
    mode.add_argument('--model-first', action='store_true',
                      help='Send every ordinary edit to a model, even one that fits. '
                           'This was the default up to version 0.9.10.')


def _repairs(args):
    """Whether this run may ask a model to merge an edit."""
    return any(getattr(args, name, False) for name in ("local_first", "model_first", "repair_pending"))


def _add_anchored_context_option(parser):
    parser.add_argument('--anchored-context', action='store_true',
                        help='Match anchored context, including omitted standalone comments, '
                             'and recognize unique complete postimages. Requires local matching.')


def _cli_provider(args, *, repair=False):
    """Bind the credential to its endpoint. Never substitute keys across providers."""
    if getattr(args, "openai", False):
        return os.environ.get("OPENAI_API_KEY", "").strip(), _OPENAI_URL
    if getattr(args, "anthropic", False):
        return _claude.api_key(), _claude.URL
    api_key, base_url = resolve_api_key(), resolve_base_url()
    if repair:
        key = get_env("PATCHLING_SMARTAPPLY_API_KEY")
        url = get_env("PATCHLING_SMARTAPPLY_BASE_URL")
        if key and key.strip():
            api_key = key
        if url and url.strip():
            base_url = url
    return api_key, base_url


def _effort(value):
    if not value.strip():
        raise argparse.ArgumentTypeError("expected a nonempty reasoning effort")
    return value.strip()


def parse_arguments():
    from . import __version__

    parser = argparse.ArgumentParser(allow_abbrev=False,
                                     description='Preview a prompt, generate a diff for review, or apply it to the project.')
    parser.add_argument('--version', action='version', version=f'%(prog)s {__version__}')
    parser.add_argument('prompt', type=str, help='Describe the change you want.')
    _add_provider_options(parser)
    parser.add_argument('--apply', action='store_true',
                        help='Generate a diff and apply it to disk. One edit that does not fit stops the whole patch '
                             'unless you add --repair. Takes precedence over --call.')
    _add_merge_options(parser, parser.add_mutually_exclusive_group())
    _add_anchored_context_option(parser)
    _apply_options.add_options(parser, generating=True)
    parser.add_argument('--prepend', type=str, default=None, help='Prepend instructions from text, a local file, or an HTTP(S) URL')

    parser.add_argument('--nobeep', action='store_false', dest='beep', default=True, help='Disable completion notification beep')
    parser.add_argument('--call', action='store_true',
                        help='Generate a diff and save it to a new diff.patch for review. Without --call or --apply, preview the prompt on the clipboard or in prompt.txt.')
    parser.add_argument('--save-diff', metavar='PATH',
                        help='Write the generated patch to a new file before --apply, or choose the output for --call.')
    parser.add_argument('--apply-json', action='store_true',
                        help='With --apply, print a JSON result on stdout. Send human-readable output to stderr.')
    parser.add_argument('files', nargs='*', default=[],
                        help='Select files or directories. Omitting paths scans the current directory. Explicit files bypass ignore rules.')
    parser.add_argument('--temperature', type=float, default=1.0, help='Temperature parameter for model creativity (0.0 to 2.0)')
    parser.add_argument('--reasoning-effort', type=_effort, help='Reasoning effort for diff generation only, e.g. xhigh.')
    parser.add_argument('--generation-timeout', type=float, help='Provider timeout in seconds for each generation attempt.')
    parser.add_argument('--openai-background', action='store_true',
                        help='With --openai, submit one Responses API diff and poll it. Temporarily stores the response.')
    parser.add_argument('--openai-completion-window', choices=tuple(_background.WINDOW_SECONDS),
                        help='With --openai-background, request a completion target for one diff. '
                             '2h and 8h select Standard processing on eligible models. Default is soonest.')
    parser.add_argument('--apply-reasoning-effort', type=_effort, help='Independent reasoning effort for the --applymodel, e.g. none.')
    parser.add_argument('--filter-reasoning-effort', type=_effort, help='Override the relevance model’s default effort.')
    parser.add_argument(
        '--max_tokens', type=int, default=None,
        help='Maximum tokens for the LLM response. When omitted, diff generation uses 30000 (64000 with --anthropic, including thinking) and smartapply sizes the budget to the input so parallel applies do not reserve a flat 30000-token balance.',
    )
    parser.add_argument('--model', type=str, default=None, help=f'Model for generating the diff (default: $PATCHLING_MODEL or {DEFAULT_MODEL}).')
    parser.add_argument(
        '--applymodel', type=str, default=None,
        help='Model for --repair, --model-first and --repair-pending '
             f'(default: $PATCHLING_SMARTAPPLY_MODEL or {DEFAULT_MODEL}).')

    parser.add_argument('--image', action='append', default=[],
                        help='Attach an image to generation. Repeat for more images. The text preview omits attachments.')

    parser.add_argument('--nowarn', action='store_true', help='Skip confirmation before filtering or generating with over 10,000 estimated text tokens and no explicit paths.')
    parser.add_argument('--anthropic_budget_tokens', type=int, default=None, help='Budget tokens for Anthropic extended thinking')
    parser.add_argument('--verbose', action='store_true', help='Show diagnostics which can include prompts and model replies.')
    parser.add_argument(
        '--filter-relevant', action='store_true',
        help='Ask a model to select files for the prompt. Even a preview can send source text and cost money. '
             'An unclear answer keeps the file. Repair can still use files omitted from the prompt.')
    parser.add_argument(
        '--filter-task', metavar='TEXT',
        help='Use this task only for relevance checks. The full positional goal still goes to generation.')
    parser.add_argument(
        '--filter-model', type=str, default=None,
        help=f'Model for --filter-relevant (default: $PATCHLING_FILTER_MODEL or {DEFAULT_FILTER_MODEL}).')
    parser.add_argument(
        '--filter-api', choices=('chat', 'decisions'),
        help='Relevance API. Default: chat. Use decisions with --openai for GPT-6 Luna predicates.')
    parser.add_argument(
        '--filter-threshold', type=float,
        help='Keep files at or above this probability with --filter-api decisions (0 to 1).')
    parser.add_argument(
        '--filter-keep', action='append', metavar='PATH',
        help='Keep this input even on a negative relevance answer. Repeat for more files. '
             'Cannot override file exclusions.')
    parser.add_argument(
        '--filter-no-score-kept', action='store_true',
        help='Skip relevance requests for --filter-keep files. Their full contents still go to generation.')
    parser.add_argument(
        '--filter-skip-over-budget', action='store_true',
        help='Skip relevance requests for optional files that cannot fit after --filter-keep files. '
             'Requires --filter-budget-bytes.')
    parser.add_argument(
        '--filter-budget-bytes', type=int, metavar='N',
        help='Limit the source section of the generation prompt to N UTF-8 bytes including file headers. '
             'Prefer higher Decisions scores. Never truncate a file.')
    parser.add_argument(
        '--filter-concurrency', type=int,
        help='Maximum number of relevance checks to run at once (default: 8).')
    parser.add_argument(
        '--filter-cache', type=str, default=None,
        help='On-disk JSON cache for relevance decisions. The key hashes prompt version, model, output-token limit, the effort actually sent, task, file path, mode, preview note, and the body sent.')
    parser.add_argument(
        '--filter-max-bytes', type=int, default=None,
        help='Apply --filter-oversize above this byte limit (default: 200000; 0 disables).')
    parser.add_argument(
        '--filter-max-tokens', type=int, default=None,
        help='Apply --filter-oversize above this token estimate (default: 12000; 0 disables).')
    parser.add_argument(
        '--filter-oversize', choices=('include', 'exclude', 'truncate'),
        help='What to do with files over the size/token threshold: include, exclude, or truncate (default: truncate).')
    parser.add_argument(
        '--filter-binary', choices=('include', 'exclude', 'truncate'),
        help='What to do with binary files: include, exclude, or truncate to a path-only preview (default: exclude).')
    parser.add_argument(
        '--filter-decisions', type=str, default=None,
        help='Write per-file relevance decisions (path, decision, reason, tokens, cached, skipped_reason) as JSON.')
    parser.add_argument(
        '--filter-skip-pattern', action='append', default=None,
        help='Additional glob to skip before the relevance check (lockfiles and minified files are skipped by default).')
    parser.add_argument(
        '--filter-no-skip-generated', action='store_true',
        help='Do not skip lockfiles and generated files (uv.lock, package-lock.json, yarn.lock, poetry.lock, *.min.js, and similar).')
    # Optional flags such as --apply may appear before, between, or after
    # file paths. parse_args treats everything after the first positional
    # file as more files, so `--apply` at the end was a filename.
    parse_fn = parser.parse_args
    if hasattr(parser, "parse_intermixed_args"):
        parse_fn = parser.parse_intermixed_args
    args = parse_fn()
    _apply_options.check_options(parser, args, generating=True)
    if not args.prompt.strip():
        parser.error("Enter a nonempty goal.")
    if args.anchored_context and args.model_first:
        parser.error("--anchored-context requires local matching. Leave out --model-first.")
    if not args.apply:
        for name in ("repair", "local_first", "model_first", "anchored_context"):
            if getattr(args, name):
                parser.error(f"--{name.replace('_', '-')} requires --apply.")
    if args.apply_json and not args.apply:
        parser.error("--apply-json requires --apply.")
    if args.save_diff is not None:
        if not args.save_diff.strip():
            parser.error("--save-diff needs a path.")
        if not (args.call or args.apply):
            parser.error("--save-diff requires --call or --apply.")
    if any(not name.strip() for name in args.files):
        parser.error("Empty input path. Specify a file or directory, or use '.' for the current directory.")
    if args.max_tokens is not None and args.max_tokens <= 0:
        parser.error("--max_tokens must be positive.")
    if args.generation_timeout is not None and not 0 < args.generation_timeout < math.inf:
        parser.error("--generation-timeout must be finite and positive.")
    if args.openai_background and not args.openai:
        parser.error("--openai-background requires --openai.")
    if args.openai_completion_window and not args.openai_background:
        parser.error("--openai-completion-window requires --openai-background.")
    if not 0 <= args.temperature <= 2:
        parser.error("--temperature must be between 0 and 2.")
    # Do not silently send an unfiltered prompt when a caller supplied
    # exclusions or other filter settings but missed the opt-in flag.
    if not args.filter_relevant:
        for name, value in vars(args).items():
            if name.startswith("filter_") and value is not None and value is not False:
                parser.error(f"Add --filter-relevant to use --{name.replace('_', '-')}.")
    for name in ("model", "applymodel", "filter_model", "filter_task", "filter_cache", "filter_decisions"):
        value = getattr(args, name)
        if value is not None and not value.strip():
            parser.error(f"--{name.replace('_', '-')} needs a value.")
    if any(not pattern.strip() for pattern in args.filter_skip_pattern or ()):
        parser.error("--filter-skip-pattern needs a pattern.")
    if any(not name.strip() for name in args.filter_keep or ()):
        parser.error("--filter-keep needs an input path.")
    if args.filter_no_score_kept and not args.filter_keep:
        parser.error("--filter-no-score-kept needs --filter-keep PATH.")
    if args.filter_skip_over_budget and args.filter_budget_bytes is None:
        parser.error("--filter-skip-over-budget needs --filter-budget-bytes N.")
    if args.filter_budget_bytes is not None and args.filter_budget_bytes <= 0:
        parser.error("--filter-budget-bytes must be positive.")
    if args.filter_concurrency is None:
        args.filter_concurrency = 8
    if args.openai:
        args.model = args.model or _OPENAI_MODEL
        args.applymodel = args.applymodel or _OPENAI_MODEL
        if args.filter_relevant:
            args.filter_model = args.filter_model or _OPENAI_MODEL
    if args.anthropic:
        _check_claude_options(parser, args, generating=True)
        args.applymodel = args.applymodel or _claude.MODEL
    if (args.recovery_dir or args.corrections) and re.search(
            r"(?:^|[-/])luna(?:$|[-./:])", resolve_model(args.model), re.IGNORECASE):
        parser.error("Choose a non-Luna author with --model for recovery or corrections. "
                     "Use --applymodel to select Luna for merges.")
    if args.filter_api == "decisions":
        if not args.openai:
            parser.error("--filter-api decisions requires --openai.")
        if args.filter_model != _OPENAI_MODEL:
            parser.error(f"--filter-api decisions requires --filter-model {_OPENAI_MODEL}.")
        if args.filter_reasoning_effort is not None:
            parser.error("--filter-reasoning-effort is incompatible with --filter-api decisions.")
        if args.filter_threshold is not None and not 0 <= args.filter_threshold <= 1:
            parser.error("--filter-threshold must be between 0 and 1.")
    elif args.filter_threshold is not None:
        parser.error("--filter-threshold requires --filter-api decisions.")
    args.filter_oversize = args.filter_oversize or "truncate"
    args.filter_binary = args.filter_binary or "exclude"
    if args.filter_concurrency <= 0:
        parser.error("--filter-concurrency must be positive.")
    if any(n is not None and n < 0 for n in (args.filter_max_bytes, args.filter_max_tokens)):
        parser.error("Filter limits must be nonnegative. Use 0 to disable a limit.")
    return args

def absolute_to_relative(absolute_path):
    cwd = os.getcwd()
    relative_path = os.path.relpath(absolute_path, cwd)
    return relative_path

def colorize_warning_warning(message):
    return f"\033[91m\033[1m{message}\033[0m"

def _model_repair(path, original, patch, model, *, batch, cli=False, force_model=False, **kwargs):
    def repair(source, diff, windowed):
        batch.check()
        options = {**kwargs, "windowed": True} if windowed else kwargs
        response = call_llm_for_apply_with_think_tool_available(
            path, source, diff, model, preserve_whitespace=True, **options,
        )
        return _clean_repair_reply(response, source, windowed, cli, diff)

    # CLI output checks also apply in local-first mode. Only --model-first
    # needs the model to rewrite every independently located hunk.
    updated = repair_with_windows(original, patch, repair, strip_bad_output, force_model=force_model)
    return _validated_rewrite(path, original, patch, updated, cli)


def _clean_repair_reply(response, source, windowed, cli=False, patch=""):
    if windowed:
        return response
    cleaned = strip_bad_output(response, source)
    if cli and cleaned and not cleaned.endswith(("\r", "\n")) and not removes_final_newline(patch):
        # The CLI supplies an omitted terminator on a terminated file. Keep
        # its original convention, including CRLF and an unterminated EOF.
        ending = re.search(r"(?:\r\n|[\r\n])\Z", source or "\n")
        if ending:
            cleaned += ending[0]
    return cleaned


def _validated_rewrite(path, original, patch, updated, cli=False):
    if updated is None:
        raise _RejectedRepair(f"LLM output for {path} did not preserve the hunk neighborhood",
                              "neighborhood_mismatch")
    if cli and not updated.strip():
        raise _RejectedRepair("refusing to write an empty model response", "empty_reply")
    if output_collapsed(original, updated, patch):
        raise _RejectedRepair(f"LLM output for {path} is empty or drastically shorter than the file",
                              "truncated_reply")
    if not llm_output_respects_diff(original, updated, patch):
        raise _RejectedRepair(
            f"LLM output for {path} did not match the diff's additions and deletions"
        )
    return updated


def call_llm_for_apply_with_think_tool_available(
    file_path, original_content, file_diff, model,
    api_key=None, base_url=None, extra_prompt=None, max_tokens=None, timeout=None, windowed=False,
    *, preserve_whitespace=False, reasoning_effort=None, _meter=None,
):
    if max_tokens is None:
        max_tokens = _merge_budget(original_content, file_diff, base_url)
    full_response = call_llm_for_apply(
        file_path, original_content, file_diff, model, api_key=api_key,
        base_url=base_url, extra_prompt=extra_prompt, max_tokens=max_tokens,
        **({"_meter": _meter} if _meter is not None else {}),
        **({"reasoning_effort": reasoning_effort} if reasoning_effort is not None else {}),
        **({"timeout": timeout} if timeout is not None else {}),
        **({"windowed": True} if windowed else {}),
    )
    return _strip_apply_reasoning(full_response, preserve_whitespace=windowed or preserve_whitespace)


def _strip_apply_reasoning(full_response, preserve_whitespace):
    parser = _lazy("XMLParser")("think")
    toolbox = create_think_toolbox()
    raw = full_response
    full_response, reasoning = swallow_reasoning(full_response, preserve_whitespace=preserve_whitespace)
    if reasoning and len(reasoning) > 0:
        log = diagnostic_logger(logger)
        log.debug("Swallowed reasoning %s", reasoning)
    notool_response = ""
    events = parser.parse(full_response)
    appended_content = ""
    for event in events:
        if event.mode == 'append':
            appended_content += event.content
        if event.mode == 'close' and appended_content and event.tool is None:
            notool_response += appended_content
        if event.mode == 'close':
            appended_content = ""
        toolbox.use(event)

    if preserve_whitespace:
        # A provider can prepend several wrappers. The parsers leave the
        # whitespace between them. Remove it and just one final separator.
        wrapper = re.compile(r"(\s*)(?:(<think>)|" + _REASONING.pattern + ")")
        pos = 0
        while match := wrapper.match(raw, pos):
            end = _after(raw, match.end(), *(["</think>"] if match[2] else _REASONING_END))
            if end < 0:
                break
            notool_response = notool_response.removeprefix(match[1])
            pos = end
        if pos:
            return re.sub(r"^(?:\r\n|[\r\n])", "", notool_response)
    elif full_response.lstrip().startswith("<think>") and notool_response.startswith("\n"):
        # The newline separating </think> from the file content is a wrapping
        # artifact, not part of the file.
        notool_response = notool_response[1:]

    return notool_response

def call_llm_for_apply(
    file_path: str,
    original_content: str,
    file_diff: str,
    model: str,
    api_key: str | None = None,
    base_url: str | None = None,
    extra_prompt: str | None = None,
    max_tokens: int | None = None,
    timeout: float | None = None,
    windowed: bool = False,
    *, reasoning_effort: str | None = None, _meter=None,
) -> str:
    """AI-powered diff application with conflict resolution.
    
    Internal workhorse for smartapply that handles individual file patches.
    Uses LLM to reconcile diffs while preserving code structure and context.

    Args:
        file_path: Target file path (used for context/error messages)
        original_content: Current file content as string
        file_diff: Unified diff snippet to apply
        model: LLM identifier for processing
        api_key: Optional override for LLM API credentials
        base_url: Optional override for LLM API endpoint

    Returns:
        Updated file content as string with diff applied

    Raises:
        APIError: If LLM processing fails

    Example:
        >>> updated = call_llm_for_apply(
        ...     file_path='utils.py',
        ...     original_content='def old(): pass',
        ...     file_diff='''@@ -1 +1 @@
        ...                  -def old()
        ...                  +def new()''',
        ...     model='tencent/hy4-flash'
        ... )
        >>> print(updated)
        def new(): pass"""
    base_url = resolve_base_url(base_url)
    request = _apply_request(file_path, original_content, file_diff, model, extra_prompt, max_tokens, timeout,
                             windowed, base_url, reasoning_effort=reasoning_effort)
    api_key = _provider_key(resolve_api_key(api_key), repair=True)
    if base_url == _claude.URL:
        send = partial(_claude.generate, api_key=api_key, model=model, messages=request["messages"],
                       max_tokens=request["max_tokens"], reasoning_effort=reasoning_effort, timeout=timeout)
    else:
        client = _lazy("OpenAI")(api_key=api_key, base_url=base_url, max_retries=0)
        send = partial(client.chat.completions.create, **request)
    start_time = time.time()
    if _meter is not None:
        _meter.start(model)
    response = send()
    if _meter is not None:
        _meter.record(response)
    return _apply_response(response, file_path, start_time)


def _apply_request(file_path, original_content, file_diff, model, extra_prompt, max_tokens, timeout,
                   windowed, base_url, *, reasoning_effort=None):
    system_prompt = APPLY_REGION_PROMPT if windowed else APPLY_SYSTEM_PROMPT
    shown = original_content
    if base_url == _claude.URL:
        # The template ends the last line itself. Claude copies the blank line
        # a second break leaves, and the literal check then refuses the reply.
        shown = shown.removesuffix("\n")
    user_prompt = f"""File: {file_path}
{'Excerpt' if windowed else 'File contents'}:
```
{shown}
```

Diff to apply:
```diff
{file_diff}
```

{APPLY_REMINDER}"""
    if extra_prompt:
        user_prompt += f"\n\n{extra_prompt}"
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": model_user_prompt(model, system_prompt, user_prompt)},
    ]
    if max_tokens is None:
        max_tokens = _merge_budget(original_content, file_diff, base_url)
    return _chat_request(model, messages, max_tokens, 0.0, reasoning_effort, timeout=timeout, base_url=base_url)


def _apply_response(response, file_path, start_time):
    try:
        full_response = _completion.assistant_text(response)
    except ValueError as exc:
        raise SmartApplyError(f"LLM returned no content while applying {file_path}. {exc}") from exc
    elapsed = time.time() - start_time
    minutes, seconds = divmod(int(elapsed), 60)
    time_str = f"{minutes}m {seconds}s" if minutes else f"{seconds}s"
    log = diagnostic_logger(logger)
    # The caller still needs to validate the reply and recheck the file.
    log.info("Repair reply for %s received in %s.", file_path, time_str)
    return full_response

def build_environment_from_filelist(file_list, cwd):
    """Build environment string from list of file paths"""
    files_dict = {}
    for file_path in file_list:
        relative_path = os.path.relpath(file_path, cwd)
        try:
            with open(file_path, 'r') as f:
                content = f.read()
            files_dict[relative_path] = content
        except UnicodeDecodeError:
            logger.info("Skipping file %s due to UnicodeDecodeError", file_path)
            continue
        except IOError as e:
            logger.info("Error reading %s: %s", file_path, e)
            continue
    return build_environment(files_dict)

@dataclass
class SmartApplyResult:
    """Outcome of the filesystem CLI applier; successful writes are not rolled back."""

    succeeded: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()
    failures: dict[str, str] = field(default_factory=dict)
    error: str | None = None
    rejected_repairs: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.error is None and not self.failures

    def report(self):
        # Provider exceptions can quote request content. Emit paths and
        # typed outcomes only, never the raw exceptions or model reply.
        return dict(changed=self.succeeded, unchanged=self.skipped, failed=sorted(self.failures),
                    rejected_repairs=self.rejected_repairs, preflight_failed=self.error is not None)


class _RepairMeter:
    """One CLI invocation. Concurrent repairs may use several regions per file."""

    def __init__(self):
        self._lock = Lock()
        self.summary = dict(model=None, requests=0, replies=0, with_usage=0,
                            prompt_tokens=0, completion_tokens=0, total_tokens=0)

    def start(self, model):
        with self._lock:
            self.summary["model"] = model
            self.summary["requests"] += 1

    def record(self, response):
        prompt, completion, total = _completion.token_counts(
            _completion.field(response, "usage"), pricing=_completion.field(response, "x_nanogpt_pricing")
        )
        with self._lock:
            self.summary["replies"] += 1
            self.summary["with_usage"] += int(total > 0)
            self.summary["prompt_tokens"] += prompt
            self.summary["completion_tokens"] += completion
            self.summary["total_tokens"] += total


def smart_apply_patch(project_dir, diff_text, user_prompt, args, original_files=None, *, _meter=None):
    """
    Apply files concurrently and return a structured filesystem outcome.

    A per-file refusal, unsafe path, or filesystem error fails the aggregate
    result. Other files may already have been written: this CLI helper is not
    a project-wide transaction. The in-memory public ``smartapply`` API keeps
    its existing return and exception contract.

    Without ``args.local_first`` or ``args.model_first`` no model is called.
    Then one edit that does not fit leaves every file alone.
    """
    from ._application import _offline, number_notes
    if not _repairs(args):
        return _offline(project_dir, diff_text, args, getattr(args, "_trace", []), original_files)
    start_time = time.time()
    try:
        parsed_diffs = _patch_groups(diff_text, anchored=getattr(args, "anchored_context", False),
                                     files=_ProjectFiles(project_dir))
        if original_files is not None:
            original_files = {str(Path(path)): text for path, text in original_files.items()}
        targets = _disk_targets(project_dir, (path for path, _ in parsed_diffs), original_files=original_files)
    except (ValueError, OSError, RuntimeError) as exc:
        print(colorize_warning_warning(str(exc)))
        return SmartApplyResult(error=str(exc))
    green = "\033[92m"
    blue = "\033[94m"
    reset = "\033[0m"

    if len(parsed_diffs) == 0:
        message = "There were no entries in this diff. The LLM may have returned something invalid."
        print(colorize_warning_warning(message))
        return SmartApplyResult(error=message)
    noun = "file" if len(parsed_diffs) == 1 else "files"
    print(f"Applying patch to {len(parsed_diffs)} {noun}.")
    success_files = []
    skipped_files = []
    failures = {}
    rejected_repairs = []
    success_lock = Lock()
    batch = _RepairBatch()
    trace = getattr(args, "_trace", None)
    traces = {path: [] for path, _ in parsed_diffs} if trace is not None else None

    def record(file_path, changed, notes=()):
        with success_lock:
            if changed:
                print("\n".join([f"Updated {file_path}.", *notes]))
                success_files.append(file_path)
            else:
                print(f"No changes needed for {file_path}.")
                skipped_files.append(file_path)

    def process_file(file_patch):
        file_path, sections = file_patch
        plan = None
        repairing = False
        try:
            full_path = targets[file_path]
            if VERBOSE:
                print(f"Processing file: {file_path}")
            if is_parsed_edit_block(sections[0]):
                changed = apply_edit_files(project_dir, [(file_path, sections[0])], original_files=original_files)
                record(file_path, changed)
                return
            # Compare the prompt snapshot with disk before requesting repairs
            # and recheck before writing, including for creates and deletes.
            def read_current():
                _disk_targets(project_dir, [file_path], original_files=original_files)
                try:
                    return full_path.read_bytes().decode("utf-8")
                except FileNotFoundError:
                    return None

            original_content = read_current()
            if original_content is None and len(sections) == 1 and is_deletion_patch(sections[0]):
                print(colorize_warning_warning(f"File {file_path} not found - skipping deletion"))
                with success_lock:
                    skipped_files.append(file_path)
                return

            if original_files is not None and str(Path(file_path)) in original_files:
                mapped = original_files[str(Path(file_path))]
                if isinstance(mapped, (bytes, bytearray)):
                    mapped = bytes(mapped).decode("utf-8")
                if original_content != mapped:
                    raise SmartApplyError("File changed since the prompt was prepared")
            if original_content is None:
                print(f"File {file_path} does not exist, treating as new file")

            # The main CLI's --model only selects diff generation. The apply
            # command maps its --model flag to this same applymodel attribute.
            explicit_model = (getattr(args, "applymodel", None) or "").strip()
            if explicit_model:
                model = explicit_model
            else:
                model = (get_env("PATCHLING_SMARTAPPLY_MODEL") or "").strip() or DEFAULT_MODEL

            local_first = getattr(args, "local_first", False)
            notes = []

            with cli_diagnostics(getattr(args, "verbose", False)):
                updated_content = original_content
                for number, file_diff in enumerate(sections, 1):
                    if traces is not None:
                        plan = plan_section(updated_content or "", file_diff, file_path, number)
                        traces[file_path].extend(plan.decisions)
                    # A mismatch elsewhere must not turn this local match into
                    # a model rewrite. Keep the same stale-file checks for both.
                    if local_first:
                        operation = _try_cli_match(file_path, updated_content, file_diff,
                                                   anchored_context=getattr(args, "anchored_context", False),
                                                   plan=plan, nearest=True)
                    else:
                        operation = _check_file_operation(updated_content, file_diff)
                        if operation is None:
                            # Refuse added lines that may already be there. No reply can settle that.
                            _try_local_apply(file_path, updated_content, file_diff, True)
                    if operation is not None:
                        if local_first and operation[0] == "clean":
                            notes.extend(number_notes(file_path, updated_content, file_diff))
                        status, updated_content = operation
                        if plan:
                            plan.matched(status)
                        if local_first and getattr(args, "verbose", False):
                            print(f"Applied {file_path} locally ({status}).")
                    else:
                        if getattr(args, "_correction_only", False):
                            raise SmartApplyError("Unresolved corrective edit")
                        repairing = True
                        batch.check()
                        api_key, base_url = _cli_provider(args, repair=True)
                        if problem := _missing_provider(args, api_key):
                            raise _MissingProviderKeyError(problem)
                        print(f"Applying {file_path} using model {green}{model}{reset} at {blue}{domain_for_url(base_url)}{reset}.")
                        updated_content = _model_repair(
                            file_path, updated_content or "", file_diff, model, batch=batch,
                            cli=True, force_model=not local_first,
                            api_key=api_key, base_url=base_url,
                            extra_prompt=f"This changeset is from the following instructions:\n{user_prompt}",
                            reasoning_effort=getattr(args, "apply_reasoning_effort", None),
                            **({"_meter": _meter} if _meter is not None else {}),
                            max_tokens=args.max_tokens)
                        if plan:
                            plan.repaired("accepted")
                        repairing = False
            if read_current() != original_content:
                raise SmartApplyError("File changed while applying the patch")
            changed = updated_content != original_content
            if changed:
                write_files([(full_path, None if updated_content is None else updated_content.encode("utf-8"))])
            record(file_path, changed, notes)
        except Exception as e:
            rejected = isinstance(e, _RejectedRepair) or (trace is not None and isinstance(e, IncompleteCompletionError))
            if repairing and plan:
                plan.repaired("rejected" if rejected else "failed", _reply_problem(e) if rejected else "provider_error")
            if traces is not None and plan is not None:
                for i, patch in enumerate(sections[number:], number + 1):
                    traces[file_path].extend(plan_section("", patch, file_path, i, blocked=True).decisions)
            with success_lock:
                batch.failed(e)
                failures[file_path] = str(e)
                if rejected:
                    rejected_repairs.append(file_path)
            detail = str(e)
            if repairing and trace is not None:
                detail = _reply_problem(e) if rejected else "provider_error"
            print(f"\033[1;31mFailed to process {file_path}: {detail}\033[0m")

    with ThreadPoolExecutor(max_workers=_DEFAULT_APPLY_CONCURRENCY) as pool:
        list(pool.map(process_file, parsed_diffs))
    if traces is not None:
        for decisions in traces.values():
            trace.extend(decisions)
    elapsed = time.time() - start_time
    minutes, seconds = divmod(int(elapsed), 60)
    time_str = f"{minutes}m {seconds}s" if minutes else f"{seconds}s"
    if failures:
        print(f"\033[1;31mApply failed. {len(success_files)} changed, {len(skipped_files)} unchanged, "
              f"{len(failures)} failed.\033[0m")
        if success_files:
            print("Successful changes are still on disk.")
        print("Inspect the project before retrying.")
    else:
        written = "file" if len(success_files) == 1 else "files"
        print(f"\033[1;32mApply finished in {time_str}. {len(success_files)} {written} changed, {len(skipped_files)} unchanged or already absent.\033[0m")
    return SmartApplyResult(
        succeeded=tuple(sorted(success_files)),
        skipped=tuple(sorted(skipped_files)),
        failures=dict(sorted(failures.items())),
        rejected_repairs=tuple(sorted(rejected_repairs)),
    )

def save_files(files_dict: Mapping[str, str], target_directory: str | Path) -> None:
    """
    Save files from a dictionary mapping relative file paths to file contents
    into the specified target directory.

    Args:
        files_dict (dict): A dictionary where keys are file paths (relative)
                           and values are the corresponding file contents.
        target_directory (str or Path): The directory where files will be saved.
    """
    if not isinstance(files_dict, Mapping) or not isinstance(target_directory, (str, os.PathLike)):
        raise TypeError("save_files expects a mapping of paths to text followed by a directory")
    if not all(isinstance(content, str) for content in files_dict.values()):
        raise TypeError("save_files expects file contents as strings")
    targets = _disk_targets(target_directory, files_dict)
    # Encode everything before touching the disk. Text mode's newline applies.
    writes = [(targets[path], content.replace("\n", os.linesep).encode("utf-8"))
              for path, content in files_dict.items()]
    target_directory = Path(target_directory)
    # Create the target directory if it doesn't exist.
    target_directory.mkdir(parents=True, exist_ok=True)
    
    write_files(writes)
    for full_path, _ in writes:
        logger.info("Saved: %s", full_path)

def _fit_filter_inputs(result, files, sizes, keep, budget):
    """Apply local prompt constraints after classification, outside the cache."""
    required = set(keep)
    ranked = []
    for d in result.decisions:
        policy = d.skipped_reason not in (None, "truncated")
        if d.path in keep and policy and d.decision == "no":
            raise ValueError(f"--filter-keep cannot override {d.skipped_reason} exclusion: {d.path}")
        if d.failed_open or (policy and d.decision == "yes"):
            required.add(d.path)
        elif d.path not in keep and d.decision == "yes":
            ranked.append(d)
    mandatory = sum(sizes[p] for p in required)
    if budget is not None and mandatory > budget:
        raise ValueError(f"Required files need {mandatory} bytes. Increase --filter-budget-bytes "
                         "to retain explicit inclusions and uncertain answers.")
    selected = set(required)
    used = mandatory
    # Stable ties, including chat's unscored yes answers. A file that does not
    # fit need not prevent a smaller, lower-ranked file from fitting.
    for d in sorted(ranked, key=lambda d: d.probability or 0, reverse=True):
        cost = sizes[d.path]
        if budget is None or used + cost <= budget:
            selected.add(d.path)
            used += cost
    if not selected and ranked:
        raise ValueError("No relevant file fits. Increase --filter-budget-bytes.")
    if not selected and any(d.skipped_reason == "budget" for d in result.decisions):
        raise ValueError("No file selected with unscored inputs. Increase --filter-budget-bytes.")
    for d in result.decisions:
        if d.path in keep:
            d.decision = "yes"
            d.reason = f"Required by --filter-keep. {d.reason}"
        elif d.path not in selected and d.decision == "yes":
            d.decision = "no"
            d.reason = f"Omitted by --filter-budget-bytes. {d.reason}"
    result.files = {path: content for path, content in files.items() if path in selected}
    if budget is not None:
        print(f"Generation source: {used}/{budget} bytes.")


def _apply_relevance_filter(project_files, task, args, *, previous_report=None, summary=None):
    """Narrow the generation prompt, retaining inconclusive answers.

    Decisions use working-directory-relative paths, just like the prompt.
    The caller keeps the original snapshot for stale checks and repair.
    """
    from .relevance import filter_relevant, format_filter_summary

    files_dict = {}
    order = []
    for file, content in project_files:
        rel = absolute_to_relative(file)
        files_dict[rel] = content
        order.append((rel, file, content))

    keep = {absolute_to_relative(path) for path in getattr(args, "filter_keep", None) or ()}
    budget = getattr(args, "filter_budget_bytes", None)
    if keep or budget is not None:
        missing = keep.difference(files_dict)
        if missing:
            raise ValueError(f"--filter-keep path is outside the selected input: {sorted(missing)[0]}")
        sizes = {rel: len(_cli_files_content([(path, body)]).encode("utf-8")) for rel, path, body in order}
        if budget is not None and sum(sizes[p] for p in keep) > budget:
            raise ValueError("Files in --filter-keep exceed --filter-budget-bytes.")

    options = dict(
        model=args.filter_model,
        concurrency=args.filter_concurrency,
        cache=_cli_cache(args.filter_cache),
        on_oversize=args.filter_oversize,
        on_binary=args.filter_binary,
    )
    if getattr(args, "openai", False):
        options["api_key"], options["base_url"] = _cli_provider(args)
    if getattr(args, "filter_api", None):
        options["api"] = args.filter_api
    if getattr(args, "filter_threshold", None) is not None:
        options["threshold"] = args.filter_threshold
    if getattr(args, "filter_no_score_kept", False):
        options["keep_paths"] = keep
    if getattr(args, "filter_skip_over_budget", False):
        # Only pinned inputs are known before classification. Never deduct a
        # speculative match or the size of a truncated classifier preview.
        remaining = budget - sum(sizes[p] for p in keep)
        options["budget_exclusions"] = {
            path for path, size in sizes.items() if path not in keep and size > remaining
        }
    extra_patterns = list(getattr(args, "filter_skip_pattern", None) or [])
    if getattr(args, "filter_no_skip_generated", False):
        options["skip_patterns"] = extra_patterns
    elif extra_patterns:
        from .relevance import DEFAULT_SKIP_PATTERNS

        options["skip_patterns"] = list(DEFAULT_SKIP_PATTERNS) + extra_patterns
    if getattr(args, "filter_reasoning_effort", None) is not None:
        options["reasoning_effort"] = args.filter_reasoning_effort
    # Omitting the flag uses the library default. 0 disables that limit.
    if args.filter_max_bytes is not None:
        options["max_bytes"] = None if args.filter_max_bytes <= 0 else args.filter_max_bytes
    if args.filter_max_tokens is not None:
        options["max_tokens"] = None if args.filter_max_tokens <= 0 else args.filter_max_tokens

    print(f"Relevance filter: checking {len(files_dict)} {'file' if len(files_dict) == 1 else 'files'}...")
    try:
        result = filter_relevant(files_dict, task, **options)
    except Exception as exc:
        print(f"\033[1;31mRelevance filter failed: {exc}\033[0m")
        sys.exit(1)

    if not result.rejected_status:
        if keep or budget is not None:
            _fit_filter_inputs(result, files_dict, sizes, keep, budget)
        print(format_filter_summary(result, verbose=getattr(args, "verbose", False)))
    if summary is not None:
        summary["filter"] = dict(
            model=result.model, examined=len(result.decisions), selected=len(result.files),
            cached=sum(d.cached for d in result.decisions), failed_open=len(result.failed_open),
            prompt_tokens=result.billed_prompt_tokens, completion_tokens=result.billed_completion_tokens,
            total_tokens=result.billed_tokens,
        )
    if getattr(args, "filter_decisions", None):
        report = Path(args.filter_decisions)
        report.parent.mkdir(parents=True, exist_ok=True)
        _publish_text(report, json.dumps(result.to_dict(), indent=2) + "\n", previous=previous_report)
        print(f"Wrote relevance decisions to {report}")

    if result.rejected_status:
        action = "Check your balance." if result.rejected_status == 402 else "Check your key and model access."
        raise ValueError(f"Provider rejected the filter (HTTP {result.rejected_status}). {action}")

    generating = getattr(args, "call", False) or getattr(args, "apply", False)
    checked = [d for d in result.decisions if d.skipped_reason in (None, "truncated")]
    if generating and checked and all(d.failed_open for d in checked):
        raise ValueError("All answers were uncertain. Check the filter model or rerun without --filter-relevant.")
    kept = set(result.files)
    narrowed = [(file, content) for rel, file, content in order if rel in kept]
    if not narrowed:
        if generating:
            print("Relevance filter kept 0 files. Generating from the goal without source files.")
        else:
            print("Relevance filter kept 0 files. The prompt will contain no source files.")
    return narrowed


def _save_review_diff(path: Path, diff_text: str) -> None:
    """Publish the complete patch without replacing a concurrent writer's file."""
    if not parse_diff_per_file(diff_text):
        raise ValueError("the response contains no file patches")
    _publish_text(path, diff_text)


def _publish_text(path: Path, text: str, *, previous: bytes | None = None) -> None:
    """Publish a complete, private UTF-8 file. Only refresh a known, unchanged report."""
    staged = tempfile.NamedTemporaryFile(dir=path.parent, prefix=".patchling-", delete=False)
    try:
        with staged:
            staged.write(text.encode("utf-8"))
        if previous is None:
            os.link(staged.name, path)
        else:
            if path.is_symlink() or not path.is_file() or path.stat().st_nlink > 1 or path.read_bytes() != previous:
                raise ValueError(f"{path} changed while filtering. Choose a new --filter-decisions path.")
            os.replace(staged.name, path)
    finally:
        Path(staged.name).unlink(missing_ok=True)


def _check_filter_output(path, option, *, cache=False):
    """Return cache entries for merging or the exact decision report for a later comparison."""
    if path.is_symlink():
        raise ValueError(f"{option} cannot replace a symbolic link: {path}")
    if not path.exists():
        for parent in path.parents:
            if parent.exists() or parent.is_symlink():
                if not parent.is_dir() or not os.access(parent, os.W_OK | os.X_OK):
                    raise ValueError(f"{option} requires a writable directory: {parent}")
                break
        return
    if not path.is_file() or path.stat().st_nlink > 1:
        raise ValueError(f"{option} requires a separate regular file: {path}")
    previous = path.read_bytes()
    try:
        data = json.loads(previous.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        data = None
    valid = isinstance(data, dict) and (
        (data.get("version") == 1 and isinstance(data.get("entries"), dict))
        if cache else
        (isinstance(data.get("decisions"), list) and isinstance(data.get("files"), list))
    )
    if not valid:
        raise ValueError(f"{option} would overwrite an unrelated file: {path}. Choose another path.")
    return data["entries"] if cache else previous


class _CliCache(RelevanceCache):
    @staticmethod
    def _entries_for_merge(target):
        # The destination may have changed during the request. Validate it
        # again under the shared write lock, preserving other writers' entries.
        return _check_filter_output(Path(target), "Cache", cache=True) or {}


def _cli_cache(value):
    return _CliCache(value) if value else value


def _filter_artifacts(files, *, cache=None, reserved=()):
    """Keep filter inputs and outputs separate, including the shared cache lock directory."""
    paths = set()
    if cache:
        lock = Path(str(Path(cache).resolve()) + ".lock")
        if lock.is_symlink() or (lock.exists() and not lock.is_dir()):
            raise ValueError(f"The cache needs a separate lock directory at {lock}. Choose another cache path.")
        paths.add(lock.resolve())
    for value in [cache, *files]:
        if not value:
            continue
        resolved = Path(value).resolve()
        if any(resolved.is_relative_to(other) or other.is_relative_to(resolved) for other in paths):
            raise ValueError(f"Choose separate paths for filter files and the cache lock directory. Conflict at {value}.")
        paths.add(resolved)
    for name in reserved:
        fixed = Path(name).resolve()
        if any(path.is_relative_to(fixed) or fixed.is_relative_to(path) for path in paths):
            raise ValueError(f"Choose a filter output separate from {name}.")
    return paths


def _filter_outputs(args):
    if not args.filter_relevant:
        return set(), None
    reserved = ["diff.patch", "prompt.txt"]
    if getattr(args, "save_diff", None):
        reserved.append(args.save_diff)
    paths = _filter_artifacts([args.filter_decisions], cache=args.filter_cache, reserved=reserved)
    if args.filter_cache:
        _check_filter_output(Path(args.filter_cache), "--filter-cache", cache=True)
    previous = None
    if args.filter_decisions:
        previous = _check_filter_output(Path(args.filter_decisions), "--filter-decisions")
    return paths, previous


def _cli_project_files(args, root, outputs):
    files = {}
    scan_options = {"exclude_paths": outputs} if outputs else {}
    for name in args.files or [root]:
        path = Path(name)
        if outputs and any(path.resolve().is_relative_to(output) for output in outputs):
            raise ValueError(f"A filter output is also an input: {path}. Choose another output.")
        if path.is_file():
            path = _input_path(path, file=True)
            try:
                files[absolute_to_relative(path)] = path.read_bytes().decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError(f"Expected a UTF-8 text file: {path}") from exc
        elif path.is_dir():
            for file, text in load_project_files(path, root, **scan_options):
                files[absolute_to_relative(file)] = text
        else:
            raise ValueError(f"Input file or directory not found: {path}")
    return list(files.items())


def _cli_prepend(value):
    if not value:
        return ""
    if value.lower().startswith(("http://", "https://")):
        import urllib.request
        try:
            with urllib.request.urlopen(value, timeout=30) as response:
                value = response.read().decode("utf-8")
        except (OSError, ValueError, HTTPException) as exc:
            raise ValueError(f"Could not read the complete --prepend URL as UTF-8: {exc}") from exc
    elif os.path.isfile(value):
        value = load_prepend_file(value)
    return value + "\n" if value else ""


def _clipboard_command():
    if sys.platform == "darwin" and shutil.which("pbcopy"):
        return ["pbcopy"]
    if sys.platform.startswith("linux"):
        if shutil.which("wl-copy"):
            return ["wl-copy"]
        if shutil.which("xclip"):
            return ["xclip", "-selection", "clipboard"]
    return None


def _save_preview(prompt):
    command = _clipboard_command()
    if command:
        try:
            subprocess.run(command, input=prompt.encode("utf-8"), check=True)
            return f"clipboard ({command[0]})"
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"Clipboard write failed: {exc}. Trying prompt.txt.")
    _publish_text(Path("prompt.txt"), prompt)
    return "prompt.txt"


def _cli_files_content(project_files, *, verbose=False):
    parts = []
    for file, content in project_files:
        rel = absolute_to_relative(file)
        if verbose:
            print(f"Including {_count_prompt_tokens(content):5d} tokens", rel)
        parts.append(f"File: {rel}\nContent:\n{content}\n")
    return "".join(parts)


def main():
    # Adding color support for Windows CMD
    if os.name == 'nt':
        os.system('color')

    return _apply_options.run(parse_arguments(), _run_cli)


def _run_cli(args, report=None):
    global VERBOSE
    VERBOSE = args.verbose

    user_prompt = args.prompt
    project_dir = os.getcwd()
    destination = getattr(args, "save_diff", None)
    review_path = Path(destination or "diff.patch")
    save_proposal = destination is not None or (args.call and not args.apply)
    if save_proposal:
        if os.path.lexists(review_path):
            print(f"Refusing to overwrite {review_path}. Move it before generating a new patch.")
            return 1
        if not review_path.parent.is_dir() or not os.access(review_path.parent, os.W_OK | os.X_OK):
            print(f"Choose an existing, writable directory for {review_path}.")
            return 1
    if not args.call and not args.apply and not _clipboard_command() and os.path.lexists("prompt.txt"):
        print("Refusing to overwrite prompt.txt. Move it before creating another preview.")
        return 1

    api_key, base_url = _cli_provider(args)
    if (args.apply or args.call or args.filter_relevant) and (problem := _missing_provider(args, api_key)):
        print(problem)
        return 1
    if (args.apply or args.call) and not (api_key or "").strip():
        print("Set PATCHLING_LLM_API_KEY before generating a diff.")
        return 1

    try:
        with cli_diagnostics(args.verbose):
            outputs, previous_report = _filter_outputs(args)
            original_project_files = _cli_project_files(args, project_dir, outputs)
        encoded_images = load_images(args.image)
        prepend = _cli_prepend(args.prepend)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Could not prepare the prompt: {exc}")
        return 1

    system_prompt = prepend + _DIFF_INSTRUCTION
    if args.model is None:
        args.model = resolve_model(None)
    prompt_prefix = "\n".join(_diff_prompts(system_prompt, user_prompt, args.model)) + "\n"
    # The filter itself can send every input, even during a preview.
    if not args.nowarn and not args.files and (args.filter_relevant or args.call or args.apply):
        token_count = _count_prompt_tokens(prompt_prefix + _cli_files_content(original_project_files))
        if token_count > 10000:
            print(f"Directory scan selected about {token_count} text tokens including instructions.")
            if args.filter_relevant:
                print("Filtering can send each selected file to a model.")
            if args.apply:
                spending = "Generation and repair" if _repairs(args) else "Generation"
                print(f"{spending} can incur charges. This command can change files on disk.")
            elif args.call:
                print("Generation can incur charges. This command saves a proposal for review.")
            print("Send it? [y/N]")
            try:
                confirmation = input().strip().lower()
            except EOFError:
                confirmation = ""
            if confirmation not in ("y", "yes"):
                print("Request canceled")
                return 0

    # Filtering narrows generation only. Compare disk with the full snapshot before writing.
    project_files = original_project_files
    if args.filter_relevant:
        try:
            project_files = _apply_relevance_filter(
                project_files, args.filter_task or user_prompt, args, previous_report=previous_report, summary=report
            )
        except ValueError as exc:
            print(f"Filter stopped. No diff requested. {exc}")
            return 1
        except FileExistsError:
            print(f"{args.filter_decisions} appeared while filtering. Choose a new --filter-decisions path. No diff requested.")
            return 1
        except OSError as exc:
            print(f"Could not save the relevance decisions: {exc}")
            return 1

    files_content = _cli_files_content(project_files, verbose=VERBOSE)

    if not args.call and not args.apply:
        full_prompt = prompt_prefix + files_content
        token_count = _count_prompt_tokens(full_prompt)
        try:
            destination = _save_preview(full_prompt)
        except FileExistsError:
            print("Refusing to overwrite prompt.txt. Move it before creating another preview.")
            return 1
        except OSError as exc:
            print(f"Could not save the preview: {exc}")
            return 1
        print(f"Preview contains about {token_count} text tokens.")
        print("The sample diff is part of the instructions. No proposal requested.")
        print(f"Wrote text preview to {destination}.")
        if encoded_images:
            print(f"Image attachments omitted from preview: {len(encoded_images)}.")
        sys.exit(0)

    from ._application import apply_proposal, generation_checkpoint
    with generation_checkpoint(args, project_dir, report) as checkpoint:
        generate_max_tokens = _generation_limit(args)
        transport = {}
        cache = {}
        if report is not None and (args.openai or args.anthropic):
            transport["_cli_cache"] = cache
        if args.anthropic:
            transport["call_llm"] = _claude.generate
        if getattr(args, "openai_background", False):
            window = getattr(args, "openai_completion_window", None)
            generate = _background.generate
            if checkpoint is not None:
                from ._jobs import BackgroundCheckpoint
                generate = BackgroundCheckpoint(checkpoint, args, original_project_files, report["filter"]).generate
            transport["call_llm"] = partial(generate, completion_window=window) if window else generate
        if checkpoint is not None:
            transport.setdefault("call_llm", partial(call_llm, max_retries=0, _single_request=True))
        try:
            with cli_diagnostics(args.verbose) as cli_logger:
                full_text, diff_text, prompt_tokens, completion_tokens, total_tokens = call_llm_for_diff(
                    system_prompt, user_prompt, files_content, args.model,
                    temperature=args.temperature,
                    reasoning_effort=args.reasoning_effort,
                    timeout=args.generation_timeout,
                    api_key=api_key,
                    base_url=base_url,
                    max_tokens=generate_max_tokens,
                    budget_tokens=args.anthropic_budget_tokens,
                    images=encoded_images,
                    _cli_logger=cli_logger,
                    **transport,
                )
        except Refusal:
            raise
        except _background.SubmissionServerError as exc:
            if report is not None:
                report.update(generation_error="background_submission", generation_http_status=exc.status,
                              generation_retry_after=exc.retry_after)
            print(f"{exc} No job ID or proposal received. Provider usage is unknown. "
                  "A new generation can incur another charge.")
            return 1
        except _background.PendingResponseError:
            if report is not None:
                report["generation_error"] = "background_pending"
            print("OpenAI accepted the background request. The result is still unknown. "
                  "No proposal saved or applied. A new generation can incur another charge.")
            if checkpoint is not None:
                print(f"Read it later with {shlex.join(['patchling-apply', '--reconnect', args.recovery_dir])}.")
            return 1
        except _claude.RequestError as exc:
            if report is not None:
                report.update(generation_error=exc.kind, generation_http_status=exc.status_code)
            print(f"{exc} No proposal saved or applied.")
            return 1
        except (_claude.DeadlineError, _background.SubmissionTimeoutError, _lazy("APITimeoutError"),
                _lazy("httpx").TimeoutException, _lazy("requests").exceptions.Timeout):
            # Callers can distinguish a lost reply from a rejected request
            # without parsing diagnostics or exposing a provider exception.
            if report is not None:
                report["generation_error"] = "timeout"
            print("Diff generation failed. No proposal saved or applied. Request timed out. "
                  "Provider usage is unknown.")
            return 1
        except Exception as exc:
            if isinstance(exc, IncompleteCompletionError) and any(exc.token_usage):
                prompt, completion, total = exc.token_usage
                if report is not None:
                    report["generation"] = dict(model=args.model, prompt_tokens=prompt,
                                                completion_tokens=completion, total_tokens=total)
                    if (args.openai or args.anthropic) and exc.prompt_cache:
                        report["generation"]["prompt_tokens_details"] = exc.prompt_cache
                print(f"The provider reported {total} tokens for incomplete generation with {args.model}.")
            if getattr(args, "diagnostics", False):
                incomplete = isinstance(exc, IncompleteCompletionError)
                # These messages are ours. A provider's could quote the prompt.
                detail = f" {exc}" if incomplete and args.anthropic else ""
                report["generation_error"] = "incomplete_reply" if incomplete else "provider_error"
                print(f"Diff generation failed. No proposal saved or applied.{detail}")
            else:
                print(f"Diff generation failed. No proposal saved or applied. {exc}")
            return 1

        if report is not None:
            report["generation"] = dict(model=args.model, prompt_tokens=prompt_tokens,
                                        completion_tokens=completion_tokens, total_tokens=total_tokens)
            if cache:
                report["generation"]["prompt_tokens_details"] = cache
        if total_tokens:
            print(f"The provider reported {total_tokens} tokens for generation with {args.model}.")
            if VERBOSE:
                print(f"Reported input and output counts were {prompt_tokens} and {completion_tokens}.")
        else:
            print("Generation token count unavailable. See provider usage for charges.")
        if args.filter_relevant or args.apply and _repairs(args):
            print("Any filtering or file repairs are separate requests.")

        exit_status = 0
        if not diff_text.strip():
            if checkpoint is not None:
                checkpoint.finish_background("failed")
            print("No diff returned. No proposal saved or applied.")
            print("Check the goal and selected files before trying again.")
            if full_text and not getattr(args, "diagnostics", False):
                print("Model reply")
                for line in full_text.splitlines():
                    print(f"  > {line}")
            if args.beep:
                print("\a")
            return 1

        original_map = ({absolute_to_relative(file): content for file, content in original_project_files}
                        if args.apply else None)
        prepared = None
        if checkpoint is not None:
            # An interrupted or failed external copy must not lose a paid
            # response. The checkpoint already holds the exact source bytes.
            from . import _recovery
            prepared = _recovery.prepare(checkpoint, args, diff=diff_text, original_files=original_map,
                                         generation=report["generation"], filtering=report["filter"])

        if save_proposal:
            # Save the exact generated text before local matching or model-based
            # repairs. A failed save must not leave a partially applied tree.
            try:
                _save_review_diff(review_path, diff_text)
            except (OSError, ValueError) as exc:
                print(f"Could not save {review_path}: {exc}")
                if not args.diagnostics:
                    print(diff_text)
                if checkpoint is not None:
                    print("The private checkpoint is complete. Resume it after reviewing the saved proposal.")
                    if args.diagnostics:
                        report["errors"].append({"reason": "save_diff_failed"})
                return 1
            if args.apply:
                print(f"Saved the generated proposal to {review_path} before application.")
            else:
                print(f"Wrote {review_path} for review. No source files changed.")

        if args.apply:
            print("\nApplying the generated patch to disk.")
            if not args.diagnostics or args.verbose:
                print(color_code_diff(diff_text))
            exit_status = apply_proposal(project_dir, diff_text, args, report, original_files=original_map,
                                         prompt=user_prompt, system=system_prompt, images=encoded_images,
                                         transport=transport, checkpoint=checkpoint, prepared=prepared)
        if args.beep:
            print("\a")

        return exit_status

_REASONING = re.compile(r">\s*Reasoning")
_REASONING_END = ("Reasoned", "seconds")


def _after(text, start, *closers):
    """Where the closers end if each follows the one before it, or -1.

    A lazy regular expression retries every pair of them. That can take
    minutes on a reply that repeats itself.
    """
    for closer in closers:
        found = text.find(closer, start)
        if found < 0:
            return -1
        start = found + len(closer)
    return start


def _cut_spans(text, opener, *closers):
    """Remove each span from an opener through its closers. Return the rest and the spans."""
    kept, spans = [], []
    start = 0
    while match := opener.search(text, start):
        end = _after(text, match.end(), *closers)
        if end < 0:
            break  # The closers cannot follow a later opener either.
        kept.append(text[start:match.start()])
        spans.append(text[match.start():end])
        start = end
    return "".join(kept) + text[start:], spans


def swallow_reasoning(full_response: str, preserve_whitespace: bool = False) -> tuple[str, str]:
    """
    Extracts and swallows the chain-of-thought reasoning section from the full LLM response.
    Assumes the reasoning block starts with a line beginning with "> Reasoning"
    and ends with a line matching 'Reasoned for <number> seconds'.

    Returns:
        A tuple (final_content, reasoning) where:
         - final_content: The response with the reasoning block removed.
         - reasoning: The extracted reasoning block, or an empty string if not found.
    """
    final_content, blocks = _cut_spans(full_response, _REASONING, *_REASONING_END)
    reasoning = "\n".join(
        "\n".join(line.lstrip('+').strip() for line in block.splitlines()).strip() for block in blocks
    )
    return (final_content if preserve_whitespace else final_content.strip()), reasoning

def strip_think_tags(response: str) -> str:
    """Remove reasoning and ``<think>`` blocks from an LLM response.

    Mirrors ``stripThinkTags`` in the JS package: swallow ``> Reasoning``
    blocks, drop closed ``<think>...</think>`` regions, and drop a dangling
    unclosed ``<think>`` so chain-of-thought is not written into a file.
    """
    if not response:
        return ""
    without_reasoning, _reasoning = swallow_reasoning(response)
    without_think, _spans = _cut_spans(without_reasoning, re.compile("<think>"), "</think>")
    return without_think.partition("<think>")[0].strip()


def strip_bad_output(updated: str, original: str) -> str:
    """
    If the LLM wrapped the file content in a Markdown code fence, unwrap it.

    Uses line-based fence detection (open on the first ``` line, close on the
    LAST ``` line) so that inner triple-backticks inside the file content do
    not truncate the result. File content — including a trailing newline — is
    preserved verbatim.
    """
    # If the file itself starts with a code fence, don't try to unwrap.
    if original.lstrip().startswith("```"):
        return updated

    lines = updated.splitlines(keepends=True)

    # Find the first line that opens a fence (possibly after a preamble).
    open_idx = None
    for i, line in enumerate(lines):
        if line.lstrip().startswith("```"):
            open_idx = i
            break
    if open_idx is None:
        return updated

    # Find the LAST line that is exactly a closing fence after the opener.
    close_idx = None
    for i in range(len(lines) - 1, open_idx, -1):
        if lines[i].strip() == "```":
            close_idx = i
            break
    if close_idx is None:
        return updated

    source = original.splitlines()
    if open_idx:
        # Preserve a Markdown document containing its own examples.
        existing = set(source)
        if (sum(line.lstrip().startswith("```") for line in source)
                >= sum(line.lstrip().startswith("```") for line in lines)
                or any(line.strip() and line.rstrip("\r\n") in existing for line in lines[:open_idx])):
            return updated

    inner = "".join(lines[open_idx + 1:close_idx])

    # Only discard a misplaced language label followed by the original first line.
    if lines[open_idx].strip() == "```" and source and source[0].strip():
        inner_lines = inner.splitlines(keepends=True)
        if len(inner_lines) > 1:
            first_inner = inner_lines[0].strip()
            languages = {"python", "py", "javascript", "js", "typescript", "ts", "jsx", "tsx", "html",
                         "css", "json", "yaml", "rust", "go", "bash", "sh", "ruby", "java", "cpp", "c",
                         "markdown", "md"}
            if (first_inner.lower() in languages and first_inner != source[0].strip()
                    and inner_lines[1].rstrip("\r\n") == source[0]):
                inner = "".join(inner_lines[1:])

    return inner


bind_exports(__name__)

if __name__ == "__main__":
    sys.exit(main())
