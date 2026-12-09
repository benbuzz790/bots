"""Regression tests for observability/utils bugs found in the December 2026 code study.

Covers:
- cost_calculator: cache reads charged at the saving rate instead of the paid rate,
  and cache writes ignoring the provider's cache creation premium.
- unicode_utils.clean_unicode_string: stripped all leading/trailing whitespace
  (dropping trailing newlines on every BOM-safe file write) instead of only the BOM.
- utils.logging.BotsLogger: json.dumps raised on non-serializable log data.
"""

import json

import pytest

from bots.observability.cost_calculator import calculate_cost
from bots.utils.logging import BotsLogger, LogCategory, LogLevel
from bots.utils.unicode_utils import clean_dict_strings, clean_unicode_string

SONNET = "claude-3-5-sonnet-latest"  # $3.00 / 1M input


class TestCacheReadPricing:
    """Cache reads cost (1 - cache_discount) x input price."""

    def test_anthropic_cache_read_costs_ten_percent_of_input(self):
        cost = calculate_cost("anthropic", SONNET, 0, 0, cache_read_tokens=1_000_000)
        assert cost == pytest.approx(0.30)

    def test_google_cache_read_costs_twenty_five_percent_of_input(self):
        cost = calculate_cost("google", "gemini-2.5-pro", 0, 0, cache_read_tokens=1_000_000)
        assert cost == pytest.approx(1.25 * 0.25)

    def test_openai_cache_read_costs_half_of_input(self):
        cost = calculate_cost("openai", "gpt-4o", 0, 0, cache_read_tokens=1_000_000)
        assert cost == pytest.approx(1.25)

    def test_cache_read_is_cheaper_than_uncached_input(self):
        for provider, model in [("anthropic", SONNET), ("openai", "gpt-4o"), ("google", "gemini-2.5-pro")]:
            uncached = calculate_cost(provider, model, 1_000_000, 0)
            cached = calculate_cost(provider, model, 0, 0, cache_read_tokens=1_000_000)
            assert cached < uncached, provider

    def test_deprecated_cached_tokens_parameter_uses_same_rate(self):
        # Old API: input_tokens includes the cached portion.
        cost = calculate_cost("anthropic", SONNET, 1_000_000, 0, cached_tokens=1_000_000)
        assert cost == pytest.approx(0.30)


class TestCacheWritePricing:
    def test_anthropic_cache_write_applies_creation_premium(self):
        cost = calculate_cost("anthropic", SONNET, 0, 0, cache_creation_tokens=1_000_000)
        assert cost == pytest.approx(3.00 * 1.25)

    def test_provider_without_premium_charges_plain_input(self):
        cost = calculate_cost("openai", "gpt-4o", 0, 0, cache_creation_tokens=1_000_000)
        assert cost == pytest.approx(2.50)


class TestCleanUnicodeString:
    def test_removes_leading_bom(self):
        assert clean_unicode_string("﻿hello") == "hello"

    def test_preserves_trailing_newline(self):
        assert clean_unicode_string("def f():\n    pass\n") == "def f():\n    pass\n"

    def test_preserves_leading_whitespace_after_bom(self):
        assert clean_unicode_string("﻿\n    indented\n") == "\n    indented\n"

    def test_preserves_leading_blank_lines(self):
        # Stripping leading blank lines shifted every line number in the file.
        text = "\n\nline3\n"
        assert clean_unicode_string(text).splitlines()[2] == "line3"

    def test_non_string_is_converted(self):
        assert clean_unicode_string(42) == "42"

    def test_clean_dict_strings_keeps_whitespace(self):
        assert clean_dict_strings({"k": ["a\n", "﻿b "]}) == {"k": ["a\n", "b "]}


class _Unserializable:
    def __repr__(self):
        return "<Unserializable>"


class TestBotsLoggerSerialization:
    @pytest.fixture
    def logger_instance(self, tmp_path):
        return BotsLogger(log_file=tmp_path / "bots.log", console_output=False, min_level=LogLevel.DEBUG)

    def test_structured_format_handles_unserializable_data(self, logger_instance):
        line = logger_instance._format_message(LogLevel.INFO, LogCategory.GENERAL, "msg", {"obj": _Unserializable()})
        assert json.loads(line)["data"]["obj"] == str(_Unserializable())

    def test_text_format_handles_unserializable_data(self, logger_instance):
        logger_instance.structured_format = False
        line = logger_instance._format_message(LogLevel.INFO, LogCategory.GENERAL, "msg", {"obj": _Unserializable()})
        assert "<Unserializable>" in line

    def test_structured_format_handles_unserializable_context(self, logger_instance):
        logger_instance.context_stack.append({"bot": _Unserializable()})
        line = logger_instance._format_message(LogLevel.INFO, LogCategory.GENERAL, "msg")
        assert json.loads(line)["context"][0]["bot"] == "<Unserializable>"
