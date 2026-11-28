"""PATCHLING_ is the canonical env prefix; GPTDIFF_ remains a legacy alias."""

from __future__ import annotations

import pytest

from patchling.env import get_env, set_env


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in ("PATCHLING_MODEL", "GPTDIFF_MODEL", "PATCHLING_LLM_API_KEY", "GPTDIFF_LLM_API_KEY"):
        monkeypatch.delenv(var, raising=False)
        set_env(var, None)
    yield
    set_env("PATCHLING_MODEL", None)
    set_env("GPTDIFF_MODEL", None)


def test_patchling_name_read_from_environ(monkeypatch):
    monkeypatch.setenv("PATCHLING_MODEL", "new-model")
    assert get_env("PATCHLING_MODEL") == "new-model"


def test_legacy_gptdiff_spelling_still_resolves(monkeypatch):
    monkeypatch.setenv("GPTDIFF_MODEL", "legacy-model")
    assert get_env("PATCHLING_MODEL") == "legacy-model"


def test_patchling_spelling_wins_over_legacy(monkeypatch):
    monkeypatch.setenv("PATCHLING_MODEL", "new-model")
    monkeypatch.setenv("GPTDIFF_MODEL", "legacy-model")
    assert get_env("PATCHLING_MODEL") == "new-model"


def test_legacy_lookup_also_prefers_patchling(monkeypatch):
    monkeypatch.setenv("PATCHLING_LLM_API_KEY", "new-key")
    monkeypatch.setenv("GPTDIFF_LLM_API_KEY", "legacy-key")
    assert get_env("GPTDIFF_LLM_API_KEY") == "new-key"


def test_set_env_override_with_legacy_name(monkeypatch):
    set_env("GPTDIFF_MODEL", "override-model")
    assert get_env("PATCHLING_MODEL") == "override-model"


def test_unprefixed_names_untouched(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_BUDGET_TOKENS", "1024")
    assert get_env("ANTHROPIC_BUDGET_TOKENS") == "1024"
    assert get_env("PATCHLING_NOT_A_REAL_VAR", "fallback") == "fallback"
