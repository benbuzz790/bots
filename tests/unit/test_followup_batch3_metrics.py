"""Batch 3 follow-up fixes in bots/observability/metrics.py and the provider metrics.

- The metrics module keeps its MeterProvider to itself: reset_metrics() and
  configure_metrics() never touch the OpenTelemetry global provider.
- configure_metrics() swaps the reader and keeps the session history.
- per_bot_only=True attributes usage to a bot without adding it to the global totals.
- Each bot has its own last_metrics, also when bots run at the same time.
- Gemini thinking tokens count as output tokens, for metrics and for cost.

No network: provider clients are replaced, and every bot gets an explicit dummy key.
"""

import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from opentelemetry import metrics as otel_metrics
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from bots.foundation.gemini_bots import GeminiBot
from bots.foundation.openai_bots import ChatGPT_Bot
from bots.observability import metrics
from bots.observability.config import ObservabilityConfig
from bots.observability.cost_calculator import calculate_cost


@pytest.fixture(autouse=True)
def _fresh_metrics(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    metrics.reset_metrics()
    yield
    metrics.reset_metrics()


def _config():
    return ObservabilityConfig(tracing_enabled=True, metrics_enabled=True, metrics_exporter_type="none")


def _metric_names(reader):
    data = reader.get_metrics_data()
    if data is None:
        return set()
    return {m.name for rm in data.resource_metrics for sm in rm.scope_metrics for m in sm.metrics}


# --- the meter provider is private -----------------------------------------------------


def test_setup_does_not_install_the_global_meter_provider():
    """In a fresh interpreter: after import and setup, the global provider is not ours.

    A subprocess, because the global meter provider can be set only once per process and
    an earlier test (or an earlier version of this module) may already have set it here.
    """
    code = (
        "import os\n"
        "os.environ['BOTS_OTEL_METRICS_ENABLED'] = 'true'\n"
        "os.environ['BOTS_OTEL_METRICS_EXPORTER'] = 'none'\n"
        "from opentelemetry import metrics as otel\n"
        "from opentelemetry.sdk.metrics import MeterProvider\n"
        "import bots.observability.metrics as m\n"
        "m.reset_metrics(); m.setup_metrics()\n"
        "assert m._meter_provider is not None, 'metrics did not initialize'\n"
        "assert otel.get_meter_provider() is not m._meter_provider, 'ours became the global provider'\n"
        "own = MeterProvider()\n"
        "otel.set_meter_provider(own)\n"
        "assert otel.get_meter_provider() is own, 'the application could not set its own provider'\n"
        "print('ok')\n"
    )
    env = {k: v for k, v in os.environ.items() if k != "OTEL_SDK_DISABLED"}
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=120)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith("ok")


def test_reset_leaves_the_global_meter_provider_usable():
    metrics.setup_metrics(config=_config(), reader=InMemoryMetricReader())
    global_provider = otel_metrics.get_meter_provider()
    # reset_metrics() and configure_metrics() swallow shutdown errors, so a raising mock
    # would go unnoticed: check the calls instead.
    shutdown = MagicMock()
    global_provider.shutdown = shutdown
    try:
        metrics.reset_metrics()
        metrics.configure_metrics(config=_config(), reader=InMemoryMetricReader())
    finally:
        del global_provider.shutdown

    shutdown.assert_not_called()
    assert otel_metrics.get_meter_provider() is global_provider


def test_configure_metrics_swaps_the_reader_and_keeps_history():
    first = InMemoryMetricReader()
    metrics.setup_metrics(config=_config(), reader=first)
    start = time.time() - 1
    metrics.record_tokens(100, 20, provider="openai", model="gpt-4.1")
    metrics.record_cost(0.5, provider="openai", model="gpt-4.1")

    second = InMemoryMetricReader()
    metrics.configure_metrics(config=_config(), reader=second)
    metrics.record_tokens(10, 2, provider="openai", model="gpt-4.1")

    # History survives the swap: session totals continue.
    assert metrics.get_total_tokens(start) == {"input": 110, "output": 22, "cached": 0, "total": 132}
    assert metrics.get_total_cost(start) == pytest.approx(0.5)
    # New recordings reach the new reader.
    assert "bot.tokens_used" in _metric_names(second)


# --- per-bot attribution without double counting -------------------------------------------


def test_per_bot_only_does_not_add_to_the_global_totals():
    start = time.time() - 1
    # What a built-in bot records for a call:
    metrics.record_tokens(1000, 50, provider="openai", model="gpt-4.1")
    metrics.record_cost(0.25, provider="openai", model="gpt-4.1")
    # Application code attributes that same call to a bot afterwards:
    metrics.record_tokens(1000, 50, provider="openai", model="gpt-4.1", bot_id="worker-1", per_bot_only=True)
    metrics.record_cost(0.25, provider="openai", model="gpt-4.1", bot_id="worker-1", per_bot_only=True)

    assert metrics.get_total_tokens(start)["total"] == 1050
    assert metrics.get_total_cost(start) == pytest.approx(0.25)
    assert metrics.get_bot_tokens("worker-1")["total"] == 1050
    assert metrics.get_bot_cost("worker-1") == pytest.approx(0.25)


def test_per_bot_only_needs_a_bot_id():
    with pytest.raises(ValueError):
        metrics.record_tokens(1, 1, provider="openai", model="gpt-4.1", per_bot_only=True)
    with pytest.raises(ValueError):
        metrics.record_cost(0.1, provider="openai", model="gpt-4.1", per_bot_only=True)


def test_bot_with_bot_id_is_counted_once():
    start = time.time() - 1
    bot = _openai_bot(_openai_response(prompt_tokens=1000, completion_tokens=50))
    bot.bot_id = "bot-a"

    bot.respond("hello")

    assert metrics.get_total_tokens(start)["total"] == 1050
    assert metrics.get_bot_tokens("bot-a")["total"] == 1050


# --- last metrics per bot -------------------------------------------------------------------


def _openai_response(prompt_tokens, completion_tokens):
    usage = SimpleNamespace(
        prompt_tokens=prompt_tokens, completion_tokens=completion_tokens, total_tokens=prompt_tokens + completion_tokens
    )
    message = SimpleNamespace(content="hi", role="assistant", tool_calls=None)
    response = MagicMock()
    response.usage = usage
    response.choices = [SimpleNamespace(message=message)]
    response.model_dump.return_value = {}
    return response


def _openai_bot(response, create=None, **kwargs):
    bot = ChatGPT_Bot(api_key="test-key", autosave=False, enable_tracing=False, **kwargs)
    bot.mailbox.client = MagicMock()
    bot.mailbox.client.chat.completions.create = create or MagicMock(return_value=response)
    return bot


def test_last_metrics_is_zero_before_the_first_call():
    bot = _openai_bot(_openai_response(1, 1))
    assert bot.last_metrics == {"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0, "cost": 0.0, "duration": 0.0}


def test_each_bot_keeps_its_own_last_metrics():
    small = _openai_bot(_openai_response(prompt_tokens=10, completion_tokens=1))
    large = _openai_bot(_openai_response(prompt_tokens=5000, completion_tokens=700))

    small.respond("hello")
    large.respond("hello")  # overwrites the process-wide slot

    assert small.last_metrics["input_tokens"] == 10
    assert small.last_metrics["output_tokens"] == 1
    assert large.last_metrics["input_tokens"] == 5000
    assert large.last_metrics["output_tokens"] == 700
    assert small.last_metrics["cost"] < large.last_metrics["cost"]
    # Reading does not clear.
    assert small.last_metrics["input_tokens"] == 10
    # The process-wide slot holds only the most recent call, whoever made it.
    assert metrics.get_and_clear_last_metrics()["input_tokens"] == 5000


def test_concurrent_bots_do_not_read_each_others_numbers():
    barrier = threading.Barrier(2, timeout=10)

    def make(prompt_tokens):
        def create(**kwargs):
            barrier.wait()  # both calls are in flight at the same moment
            return _openai_response(prompt_tokens=prompt_tokens, completion_tokens=prompt_tokens // 10)

        return _openai_bot(None, create=create)

    first, second = make(100), make(9000)
    threads = [threading.Thread(target=bot.respond, args=("hello",)) for bot in (first, second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)

    assert first.last_metrics["input_tokens"] == 100
    assert first.last_metrics["output_tokens"] == 10
    assert second.last_metrics["input_tokens"] == 9000
    assert second.last_metrics["output_tokens"] == 900


def test_api_call_complete_callback_gets_this_calls_metrics():
    seen = []

    class Callbacks:
        def __getattr__(self, name):
            return lambda *a, **k: None

        def on_api_call_complete(self, metadata=None):
            seen.append(metadata)

    bot = _openai_bot(_openai_response(prompt_tokens=321, completion_tokens=12), callbacks=Callbacks())

    bot.respond("hello")

    assert seen[0]["metrics"]["input_tokens"] == 321
    assert seen[0]["metrics"]["output_tokens"] == 12


def test_capture_call_metrics_collects_only_its_own_thread():
    other_done = threading.Event()

    def other_thread():
        metrics.record_tokens(7777, 777, provider="openai", model="gpt-4.1")
        other_done.set()

    with metrics.capture_call_metrics() as usage:
        metrics.record_tokens(5, 3, provider="openai", model="gpt-4.1", cached_tokens=2)
        thread = threading.Thread(target=other_thread)
        thread.start()
        other_done.wait(timeout=10)
        thread.join(timeout=10)
        metrics.record_cost(0.125, provider="openai", model="gpt-4.1")
        metrics.record_api_call(1.5, provider="openai", model="gpt-4.1")

    assert usage == {"input_tokens": 5, "output_tokens": 3, "cached_tokens": 2, "cost": 0.125, "duration": 1.5}


# --- Gemini thinking tokens -------------------------------------------------------------------


class _FakeGeminiClient:
    def __init__(self, response):
        self._response = response
        self.models = self

    def generate_content(self, model, contents, config):
        return self._response


def _gemini_response(prompt, candidates, thoughts):
    from google.genai import types

    return types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(role="model", parts=[types.Part(text="done")]))],
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=prompt,
            candidates_token_count=candidates,
            thoughts_token_count=thoughts,
            total_token_count=prompt + candidates + (thoughts or 0),
        ),
    )


@pytest.mark.parametrize("thoughts, expected_output", [(400, 450), (None, 50), (0, 50)])
def test_gemini_thinking_tokens_count_as_output(thoughts, expected_output):
    start = time.time() - 1
    bot = GeminiBot(api_key="test-key", autosave=False, enable_tracing=False)
    bot.mailbox.client = _FakeGeminiClient(_gemini_response(prompt=1000, candidates=50, thoughts=thoughts))

    assert bot.respond("hello") == "done"

    totals = metrics.get_total_tokens(start)
    assert totals["input"] == 1000
    assert totals["output"] == expected_output
    expected_cost = calculate_cost(
        provider="google", model=bot.model_engine.value, input_tokens=1000, output_tokens=expected_output
    )
    assert metrics.get_total_cost(start) == pytest.approx(expected_cost)
    assert bot.last_metrics["output_tokens"] == expected_output
