"""Regressions for CodeRabbit summary comments: tiered pricing, CLI load cursor, CLI console tracing."""

import pytest

from bots.observability.cost_calculator import calculate_cost, get_model_pricing


class TestHaiku55TieredPricing:
    def test_pricing_exposes_the_long_context_tier(self):
        pricing = get_model_pricing("anthropic", "claude-haiku-5-5")
        assert pricing["input"] == 0.10 and pricing["output"] == 0.50
        assert pricing["long_context_threshold"] == 100_000
        assert pricing["input_long"] == 0.50 and pricing["output_long"] == 2.50

    def test_prompt_at_threshold_uses_the_lower_rates(self):
        cost = calculate_cost("anthropic", "claude-haiku-5-5", 100_000, 1_000)
        assert cost == pytest.approx(100_000 * 0.10 / 1e6 + 1_000 * 0.50 / 1e6)

    def test_prompt_above_threshold_uses_the_upper_rates(self):
        cost = calculate_cost("anthropic", "claude-haiku-5-5", 120_000, 1_000)
        assert cost == pytest.approx(120_000 * 0.50 / 1e6 + 1_000 * 2.50 / 1e6)

    def test_cached_tokens_count_toward_the_threshold_and_use_the_upper_rate(self):
        # 10K uncached + 95K cache reads = 105K prompt tokens: upper tier for everything.
        cost = calculate_cost("anthropic", "claude-haiku-5-5", 10_000, 1_000, cache_read_tokens=95_000)
        expected = 10_000 * 0.50 / 1e6 + 1_000 * 2.50 / 1e6 + 95_000 * 0.50 * 0.1 / 1e6
        assert cost == pytest.approx(expected)

    def test_untiered_models_are_unchanged(self):
        pricing = get_model_pricing("anthropic", "claude-sonnet-5-5")
        assert "long_context_threshold" not in pricing
        cost = calculate_cost("anthropic", "claude-sonnet-5-5", 200_000, 1_000)
        assert cost == pytest.approx(200_000 * 2.00 / 1e6 + 1_000 * 10.00 / 1e6)


def test_cli_load_keeps_the_cursor_bot_load_restored(tmp_path, monkeypatch):
    """The CLI must not walk to the last leaf after Bot.load (it would enter a grafted branch)."""
    from bots.dev.cli import CLIContext, StateHandler
    from bots.foundation.base import Bot
    from bots.testing.mock_bot import MockBot

    bot = MockBot(autosave=False)
    main_node = bot.conversation._add_reply(role="user", content="main thread")
    main_node._add_reply(role="assistant", content="grafted branch")
    monkeypatch.setattr(Bot, "load", staticmethod(lambda filename, api_key=None: _with_cursor(bot, main_node)))
    path = tmp_path / "saved.bot"
    path.write_text("{}")

    context = CLIContext()
    StateHandler()._load_bot_from_file(str(path), context)

    assert context.bot_instance.conversation is main_node


def _with_cursor(bot, node):
    bot.conversation = node
    return bot


def test_console_span_processors_are_removed_from_the_active_provider(monkeypatch):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import ConsoleSpanExporter, SimpleSpanProcessor, SpanExporter

    import bots.dev.__main__ as cli_main
    from bots.observability import tracing

    class _Keep(SpanExporter):
        def export(self, spans):
            return None

    provider = TracerProvider()
    console = SimpleSpanProcessor(ConsoleSpanExporter())
    other = SimpleSpanProcessor(_Keep())
    provider.add_span_processor(console)
    provider.add_span_processor(other)
    monkeypatch.setattr(tracing, "_tracer_provider", provider)

    assert cli_main.disable_console_span_export() == 1
    assert provider._active_span_processor._span_processors == (other,)
    assert cli_main.disable_console_span_export() == 0


def test_console_span_removal_is_a_no_op_without_tracing(monkeypatch):
    import bots.dev.__main__ as cli_main
    from bots.observability import tracing

    monkeypatch.setattr(tracing, "_tracer_provider", None)
    assert cli_main.disable_console_span_export() == 0
