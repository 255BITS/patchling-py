import warnings

import pytest

from patchling import build_environment, count_tokens


FILES = {"😀": "🐈🐈🐈🐈", "b": "z"}
ENVIRONMENT = "File: 😀\nContent:\n🐈🐈🐈🐈\nFile: b\nContent:\nz"
ESTIMATE = count_tokens(ENVIRONMENT)


def test_warning_reports_serialized_estimate_and_keeps_full_string():
    estimates = []
    budget = ESTIMATE - 1
    with pytest.warns(UserWarning, match=rf"{ESTIMATE} tokens.*budget of {budget}.*filter_relevant"):
        env = build_environment(FILES, token_budget=budget, on_token_estimate=estimates.append)
    assert env == ENVIRONMENT
    assert estimates == [ESTIMATE]


def test_strict_mode_reports_before_raising_and_accepts_exact_fit():
    estimates = []
    options = {"on_over_budget": "error", "on_token_estimate": estimates.append}
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        with pytest.raises(ValueError, match=rf"{ESTIMATE} tokens.*budget of 0.*filter_relevant"):
            build_environment(FILES, token_budget=0, **options)
        assert build_environment(FILES, token_budget=ESTIMATE, **options) == ENVIRONMENT
    assert estimates == [ESTIMATE, ESTIMATE]


def test_default_budget_warns_and_disabled_budget_still_permits_estimates():
    large = {"large": "a" * (128_000 * 4)}
    with pytest.warns(UserWarning, match="budget of 128000"):
        env = build_environment(large)
    estimates = []
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert build_environment(large, token_budget=None, on_token_estimate=estimates.append) == env
        assert build_environment({}, token_budget=0, on_token_estimate=estimates.append) == ""
    assert estimates == [count_tokens(env), 0]


@pytest.mark.parametrize("budget", [-1, 1.5, False, float("inf")])
def test_invalid_budget_fails_before_filtering(budget):
    with pytest.raises(ValueError, match="token_budget"):
        build_environment(FILES, filter_relevant=True, token_budget=budget)


def test_invalid_mode_or_callback_fails_before_filtering():
    with pytest.raises(ValueError, match="on_over_budget"):
        build_environment(FILES, filter_relevant=True, on_over_budget="truncate")
    with pytest.raises(TypeError, match="on_token_estimate"):
        build_environment(FILES, filter_relevant=True, on_token_estimate=3)
