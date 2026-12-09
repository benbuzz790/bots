"""Gemini cache reads are priced by model generation (PR #273 review).

Gemini 2.5 and later bill cache reads at 10% of input; Gemini 2.0 and 1.5 at 25%.
"""

import pytest

from bots.foundation.model_registry import get_cache_discount
from bots.observability.cost_calculator import calculate_cost


@pytest.mark.parametrize(
    "model, discount",
    [
        ("gemini-2.5-pro", 0.90),
        ("gemini-2.5-flash", 0.90),
        ("gemini-2.5-flash-lite", 0.90),
        ("gemini-3-flash-preview", 0.90),
        ("gemini-3-pro-preview", 0.90),
        ("gemini-2.0-flash", 0.75),
        ("gemini-2.0-pro", 0.75),
        ("gemini-1.5-flash", 0.75),
        ("gemini-1.5-pro", 0.75),
    ],
)
def test_google_cache_discount_depends_on_generation(model, discount):
    assert get_cache_discount("google", model) == discount


def test_gemini_20_flash_cache_read_costs_a_quarter_of_input():
    # Input $0.10 per 1M; cache reads $0.025 per 1M.
    cost = calculate_cost("google", "gemini-2.0-flash", 0, 0, cache_read_tokens=1_000_000)
    assert cost == pytest.approx(0.025)


def test_gemini_25_pro_cache_read_costs_a_tenth_of_input():
    # Input $1.25 per 1M; cache reads $0.125 per 1M.
    cost = calculate_cost("google", "gemini-2.5-pro", 0, 0, cache_read_tokens=1_000_000)
    assert cost == pytest.approx(0.125)


def test_other_providers_keep_their_single_discount():
    assert get_cache_discount("anthropic", "claude-sonnet-4-6") == 0.90
    assert get_cache_discount("openai", "gpt-4o") == 0.50
    assert get_cache_discount("unknown", "x") == 0.9
