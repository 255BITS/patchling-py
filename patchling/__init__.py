"""Natural-language diffs and resilient patch application.

Public names mirror 255BITS/patchling (the JavaScript package) in snake_case.
Existing names such as ``generate_diff`` and ``smartapply`` stay in place.
"""

from typing import TYPE_CHECKING

from ._errors import PatchError
from .applydiff import apply_diff, extract_diff_blocks, parse_diff_per_file
from ._hunks import AnchoredPlan, HunkDecision, apply_anchored, plan_anchored
from ._lazy import lazy_names
from ._partial import HunkReport, PartialResult, apply_partial
from .env import DEFAULT_BASE_URL, DEFAULT_MODEL, get_env, set_env

if TYPE_CHECKING:
    from ._background import BackgroundError, reconnect_openai_diff
    from .core import (
        SmartApplyDetailedResult,
        IncompleteCompletionError,
        SmartApplyError,
        SmartApplyFileResult,
        agenerate_diff,
        asmartapply,
        build_environment,
        call_llm,
        call_llm_for_diff,
        color_code_diff,
        generate_diff,
        load_project_files,
        openai_options,
        resolve_api_key,
        resolve_base_url,
        save_files,
        smartapply,
        smartapply_detailed,
        strip_bad_output,
        strip_think_tags,
        swallow_reasoning,
    )
    from .transforms import TransformResult, TransformRound, transform
    from .relevance import (
        DEFAULT_CONCURRENCY as DEFAULT_FILTER_CONCURRENCY,
        DEFAULT_FILTER_MODEL,
        DEFAULT_MAX_BYTES as DEFAULT_FILTER_MAX_BYTES,
        DEFAULT_MAX_OUTPUT_TOKENS as DEFAULT_FILTER_MAX_OUTPUT_TOKENS,
        DEFAULT_MAX_TOKENS as DEFAULT_FILTER_MAX_TOKENS,
        DEFAULT_SKIP_PATTERNS,
        PROMPT_VERSION,
        REASONING_EFFORT as DEFAULT_FILTER_REASONING_EFFORT,
        FilterRelevantResult,
        RelevanceCache,
        RelevanceDecision,
        afilter_relevant,
        count_tokens,
        dump_decisions,
        filter_relevant,
        format_filter_summary,
        is_binary_content,
        parse_relevance_answer,
        path_is_skipped,
        PROMPT_VERSION as FILTER_PROMPT_VERSION,
    )
else:
    # The model code loads on first use. Offline callers never wait for it.
    _EXPORTS = {
        **{name: f"._background:{name}" for name in ("BackgroundError", "reconnect_openai_diff")},
        **{name: f".core:{name}" for name in """
            SmartApplyDetailedResult IncompleteCompletionError SmartApplyError SmartApplyFileResult
            agenerate_diff asmartapply build_environment call_llm call_llm_for_diff color_code_diff
            generate_diff load_project_files openai_options resolve_api_key resolve_base_url
            save_files smartapply smartapply_detailed strip_bad_output strip_think_tags
            swallow_reasoning
        """.split()},
        **{name: f".relevance:{name}" for name in """
            DEFAULT_FILTER_MODEL DEFAULT_SKIP_PATTERNS PROMPT_VERSION FilterRelevantResult
            RelevanceCache RelevanceDecision afilter_relevant count_tokens dump_decisions
            filter_relevant format_filter_summary is_binary_content parse_relevance_answer
            path_is_skipped
        """.split()},
        "DEFAULT_FILTER_CONCURRENCY": ".relevance:DEFAULT_CONCURRENCY",
        "DEFAULT_FILTER_MAX_BYTES": ".relevance:DEFAULT_MAX_BYTES",
        "DEFAULT_FILTER_MAX_OUTPUT_TOKENS": ".relevance:DEFAULT_MAX_OUTPUT_TOKENS",
        "DEFAULT_FILTER_MAX_TOKENS": ".relevance:DEFAULT_MAX_TOKENS",
        "DEFAULT_FILTER_REASONING_EFFORT": ".relevance:REASONING_EFFORT",
        # The second name that the JS package exports.
        "FILTER_PROMPT_VERSION": ".relevance:PROMPT_VERSION",
        **{name: f".transforms:{name}" for name in ("TransformResult", "TransformRound", "transform")},
        # Submodules that `import patchling` has always made available.
        **{name: f".{name}" for name in """
            _apply_options _background _completion _decisions _journal _validation core prompts
            relevance repair_window transforms
        """.split()},
    }
    _load = lazy_names(globals(), _EXPORTS)

    def __getattr__(name):
        # Keep the value, so that replacing a name in its module later does not change it here.
        value = globals()[name] = _load(name)
        return value

    def __dir__():
        return sorted({*globals(), *_EXPORTS})


__version__ = "0.10.1"

__all__ = [
    "__version__",
    "DEFAULT_BASE_URL",
    "DEFAULT_FILTER_CONCURRENCY",
    "DEFAULT_FILTER_MAX_BYTES",
    "DEFAULT_FILTER_MAX_OUTPUT_TOKENS",
    "DEFAULT_FILTER_MAX_TOKENS",
    "DEFAULT_FILTER_MODEL",
    "DEFAULT_FILTER_REASONING_EFFORT",
    "DEFAULT_MODEL",
    "DEFAULT_SKIP_PATTERNS",
    "FILTER_PROMPT_VERSION",
    "PROMPT_VERSION",
    "FilterRelevantResult",
    "RelevanceCache",
    "RelevanceDecision",
    "BackgroundError",
    "SmartApplyDetailedResult",
    "IncompleteCompletionError",
    "SmartApplyError",
    "SmartApplyFileResult",
    "afilter_relevant",
    "agenerate_diff",
    "asmartapply",
    "TransformResult",
    "TransformRound",
    "apply_diff",
    "apply_anchored",
    "plan_anchored",
    "reconnect_openai_diff",
    "AnchoredPlan",
    "HunkDecision",
    "apply_partial",
    "PartialResult",
    "HunkReport",
    "PatchError",
    "build_environment",
    "call_llm",
    "call_llm_for_diff",
    "color_code_diff",
    "count_tokens",
    "dump_decisions",
    "extract_diff_blocks",
    "filter_relevant",
    "format_filter_summary",
    "generate_diff",
    "get_env",
    "is_binary_content",
    "load_project_files",
    "openai_options",
    "parse_diff_per_file",
    "parse_relevance_answer",
    "path_is_skipped",
    "resolve_api_key",
    "resolve_base_url",
    "save_files",
    "set_env",
    "smartapply",
    "smartapply_detailed",
    "strip_bad_output",
    "strip_think_tags",
    "swallow_reasoning",
    "transform",
]
