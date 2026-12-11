"""PR #273 review fixes in bots/observability/metrics.py.

- capture_call_metrics() nests: a caller's capture around bot.respond() receives what the
  bot records inside its own capture, once. A capture owned by a bot receives only what is
  recorded while it is the innermost owned capture, so nested bots stay separate.
- The recording functions read each instrument once, so configure_metrics() replacing the
  instruments in the middle of a recording does not raise.
"""

import threading

import pytest
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from bots.observability import metrics
from bots.observability.config import ObservabilityConfig


@pytest.fixture(autouse=True)
def _fresh_metrics():
    metrics.reset_metrics()
    yield
    metrics.reset_metrics()


def _config():
    return ObservabilityConfig(tracing_enabled=True, metrics_enabled=True, metrics_exporter_type="none")


def _record_call(input_tokens, output_tokens, cost, duration):
    metrics.record_tokens(input_tokens, output_tokens, provider="openai", model="gpt-4.1")
    metrics.record_cost(cost, provider="openai", model="gpt-4.1")
    metrics.record_api_call(duration, provider="openai", model="gpt-4.1")


# --- nested captures -------------------------------------------------------------------


def test_outer_capture_receives_what_an_inner_capture_records():
    """The documented `with capture_call_metrics(): bot.respond()` pattern, where the bot
    opens its own capture around the API call."""
    with metrics.capture_call_metrics() as outer:
        with metrics.capture_call_metrics() as inner:
            _record_call(100, 20, 0.5, 1.5)

    assert inner["input_tokens"] == 100
    assert outer["input_tokens"] == 100
    assert outer["output_tokens"] == 20
    assert outer["cost"] == pytest.approx(0.5)
    assert outer["duration"] == pytest.approx(1.5)


def test_outer_capture_receives_a_bot_owned_capture_once():
    bot = object()
    with metrics.capture_call_metrics() as outer:
        with metrics.capture_call_metrics(owner=bot) as bot_call:
            _record_call(100, 20, 0.5, 1.5)
        with metrics.capture_call_metrics(owner=bot):
            _record_call(10, 2, 0.05, 0.25)

    assert bot_call["input_tokens"] == 100
    assert outer["input_tokens"] == 110  # each call counted once
    assert outer["output_tokens"] == 22
    assert outer["cost"] == pytest.approx(0.55)
    assert outer["duration"] == pytest.approx(0.25)  # the last call's duration


def test_nested_bots_keep_their_captures_separate():
    """Bot B responds inside a tool of bot A's API call: B's usage goes to B and to the
    caller's capture, not to A."""
    bot_a, bot_b = object(), object()
    with metrics.capture_call_metrics() as caller:
        with metrics.capture_call_metrics(owner=bot_a) as a_call:
            _record_call(100, 20, 0.5, 1.5)
            with metrics.capture_call_metrics(owner=bot_b) as b_call:
                _record_call(7, 3, 0.01, 0.2)

    assert a_call["input_tokens"] == 100
    assert a_call["cost"] == pytest.approx(0.5)
    assert a_call["duration"] == pytest.approx(1.5)
    assert b_call["input_tokens"] == 7
    assert caller["input_tokens"] == 107
    assert caller["cost"] == pytest.approx(0.51)


def test_captures_in_other_threads_are_not_affected():
    with metrics.capture_call_metrics() as mine:
        thread = threading.Thread(target=_record_call, args=(50, 5, 0.1, 0.3))
        thread.start()
        thread.join()
        _record_call(1, 1, 0.001, 0.01)

    assert mine["input_tokens"] == 1


def test_recording_outside_any_capture_still_works():
    _record_call(5, 1, 0.01, 0.1)
    assert metrics.get_and_clear_last_metrics()["input_tokens"] == 5


# --- instruments replaced during a recording -------------------------------------------


class _ReplacesInstruments:
    """An instrument whose first use clears the module's instruments, the way a concurrent
    configure_metrics() call does between two updates."""

    def __init__(self):
        self.calls = []

    def add(self, amount, attributes=None):
        self._use(amount, attributes)

    def record(self, amount, attributes=None):
        self._use(amount, attributes)

    def _use(self, amount, attributes):
        self.calls.append((amount, dict(attributes or {})))
        for name in (
            "_tokens_used_counter",
            "_cost_histogram",
            "_cost_counter",
            "_api_call_duration_histogram",
            "_api_calls_counter",
            "_tool_execution_duration_histogram",
            "_tool_calls_counter",
        ):
            setattr(metrics, name, None)


def test_record_tokens_survives_instruments_replaced_midway(monkeypatch):
    metrics.setup_metrics(config=_config(), reader=InMemoryMetricReader())
    counter = _ReplacesInstruments()
    monkeypatch.setattr(metrics, "_tokens_used_counter", counter)

    metrics.record_tokens(100, 20, provider="openai", model="gpt-4.1", cached_tokens=5)

    assert [amount for amount, _ in counter.calls] == [100, 20, 5]


def test_record_cost_survives_instruments_replaced_midway(monkeypatch):
    metrics.setup_metrics(config=_config(), reader=InMemoryMetricReader())
    histogram, counter = _ReplacesInstruments(), _ReplacesInstruments()
    monkeypatch.setattr(metrics, "_cost_histogram", histogram)
    monkeypatch.setattr(metrics, "_cost_counter", counter)

    metrics.record_cost(0.5, provider="openai", model="gpt-4.1")

    assert len(histogram.calls) == 1
    assert len(counter.calls) == 1


def test_record_api_call_survives_instruments_replaced_midway(monkeypatch):
    metrics.setup_metrics(config=_config(), reader=InMemoryMetricReader())
    histogram, counter = _ReplacesInstruments(), _ReplacesInstruments()
    monkeypatch.setattr(metrics, "_api_call_duration_histogram", histogram)
    monkeypatch.setattr(metrics, "_api_calls_counter", counter)

    metrics.record_api_call(1.5, provider="openai", model="gpt-4.1")

    assert len(histogram.calls) == 1
    assert len(counter.calls) == 1


def test_recording_while_configure_metrics_runs_in_another_thread():
    metrics.setup_metrics(config=_config(), reader=InMemoryMetricReader())
    errors = []
    stop = threading.Event()

    def record():
        while not stop.is_set():
            try:
                _record_call(1, 1, 0.001, 0.01)
                metrics.record_tool_execution(0.01, tool_name="t")
                metrics.record_error("E", provider="openai", operation="api_call")
            except Exception as e:  # pragma: no cover - the failure being tested
                errors.append(e)
                return

    workers = [threading.Thread(target=record) for _ in range(4)]
    for w in workers:
        w.start()
    try:
        for _ in range(30):
            metrics.configure_metrics(config=_config(), reader=InMemoryMetricReader())
    finally:
        stop.set()
        for w in workers:
            w.join()

    assert errors == []
