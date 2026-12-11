"""Follow-up fixes to tracing setup.

- configure_exporter() and setup_tracing(exporter=...) take effect after ``import bots``,
  also for bots that already exist.
- An exporter name with no built-in exporter (jaeger, prometheus) warns instead of
  silently exporting nothing.
- BOTS_ENABLE_TRACING=false makes bots untraced unless they ask for tracing.
"""

import logging

import pytest

pytest.importorskip("opentelemetry.sdk.trace")

from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: E402

from bots.observability import metrics, tracing  # noqa: E402
from bots.observability.config import ObservabilityConfig  # noqa: E402
from bots.testing.mock_bot import MockBot  # noqa: E402


@pytest.fixture(autouse=True)
def _restore_tracing(monkeypatch):
    """Run each test with tracing on, and put the environment's setup back afterwards."""
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
    monkeypatch.delenv("BOTS_ENABLE_TRACING", raising=False)
    yield
    monkeypatch.undo()
    tracing._reset_tracing()
    tracing.setup_tracing()


def _span_names(exporter):
    return [span.name for span in exporter.get_finished_spans()]


# --- reconfiguring after import ---------------------------------------------------


def test_configure_exporter_reaches_a_bot_created_earlier():
    bot = MockBot(enable_tracing=True)  # created under the import-time setup
    exporter = InMemorySpanExporter()

    tracing.configure_exporter(exporter=exporter)
    bot.respond("hello")

    assert "bot.respond" in _span_names(exporter)


def test_setup_tracing_with_exporter_replaces_an_earlier_setup():
    tracing.setup_tracing()  # what importing bots already did
    exporter = InMemorySpanExporter()

    tracing.setup_tracing(exporter=exporter)
    MockBot(enable_tracing=True).respond("hello")

    assert "bot.respond" in _span_names(exporter)


def test_setup_tracing_without_arguments_keeps_the_current_setup():
    exporter = InMemorySpanExporter()
    tracing.configure_exporter(exporter=exporter)

    tracing.setup_tracing()  # no arguments: must not throw the exporter away
    MockBot(enable_tracing=True).respond("hello")

    assert "bot.respond" in _span_names(exporter)


def test_second_configure_exporter_moves_spans_to_the_new_exporter():
    bot = MockBot(enable_tracing=True)
    first, second = InMemorySpanExporter(), InMemorySpanExporter()

    tracing.configure_exporter(exporter=first)
    bot.respond("one")
    tracing.configure_exporter(exporter=second)
    first.clear()
    bot.respond("two")

    assert _span_names(first) == []
    assert "bot.respond" in _span_names(second)


def test_get_tracer_survives_reconfiguration():
    tracer = tracing.get_tracer("followup.test")
    exporter = InMemorySpanExporter()
    tracing.configure_exporter(exporter=exporter)

    with tracer.start_as_current_span("made-after-reconfigure"):
        pass

    assert _span_names(exporter) == ["made-after-reconfigure"]


# --- exporter names with no exporter behind them ------------------------------------


@pytest.mark.parametrize("name", ["jaeger", "prometheus", "zipkin"])
def test_unsupported_trace_exporter_warns_and_names_the_supported_ones(name, caplog):
    with caplog.at_level(logging.WARNING, logger="bots.observability.tracing"):
        tracing.setup_tracing(ObservabilityConfig(exporter_type=name))

    messages = [record.getMessage() for record in caplog.records]
    assert any(name in m and "console" in m and "otlp" in m and "none" in m for m in messages), messages
    # Tracing still works; nothing is exported.
    with tracing.get_tracer("followup.test").start_as_current_span("still-fine"):
        pass


@pytest.mark.parametrize("name", ["console", "none"])
def test_supported_trace_exporters_do_not_warn(name, caplog):
    with caplog.at_level(logging.WARNING, logger="bots.observability.tracing"):
        tracing.setup_tracing(ObservabilityConfig(exporter_type=name))

    assert [r for r in caplog.records if "Unsupported" in r.getMessage()] == []


def test_unsupported_metrics_exporter_warns(caplog):
    metrics.reset_metrics()
    try:
        with caplog.at_level(logging.WARNING, logger="bots.observability.metrics"):
            metrics.setup_metrics(ObservabilityConfig(metrics_exporter_type="prometheus"))
        messages = [record.getMessage() for record in caplog.records]
        assert any("prometheus" in m and "otlp" in m for m in messages), messages
        # Metrics are still collected in-process.
        metrics.record_cost(0.5, provider="openai", model="gpt-4o")
        assert metrics.get_and_clear_last_metrics()["cost"] == 0.5
    finally:
        metrics.reset_metrics()


# --- BOTS_ENABLE_TRACING ------------------------------------------------------------


@pytest.mark.parametrize("value", ["false", "FALSE", "0", "no", "off"])
def test_bots_enable_tracing_false_turns_default_tracing_off(monkeypatch, value):
    monkeypatch.setenv("BOTS_ENABLE_TRACING", value)

    assert MockBot()._tracing_enabled is False


def test_explicit_enable_tracing_wins_over_bots_enable_tracing(monkeypatch):
    monkeypatch.setenv("BOTS_ENABLE_TRACING", "false")

    assert MockBot(enable_tracing=True)._tracing_enabled is True


@pytest.mark.parametrize("value", [None, "true", "1", ""])
def test_default_tracing_stays_on_otherwise(monkeypatch, value):
    if value is not None:
        monkeypatch.setenv("BOTS_ENABLE_TRACING", value)

    assert MockBot()._tracing_enabled is True


def test_otel_sdk_disabled_still_wins(monkeypatch):
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    monkeypatch.setenv("BOTS_ENABLE_TRACING", "true")

    assert MockBot(enable_tracing=True)._tracing_enabled is False
