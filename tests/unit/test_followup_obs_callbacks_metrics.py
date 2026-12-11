"""Follow-up fixes to callbacks, metrics and cost recording.

- on_api_call_start / on_api_call_error and the on_step_* callbacks are called.
- Callbacks fire inside the parallel functional prompts.
- bot.response_time and bot.message_building_duration are recorded.
- A bot with a bot_id passes it to every metric it records.
- OpenAI and Gemini record cached prompt tokens and price them at the cache rate.
- ChatGPT_Bot records "api_call" (not the model name) as the error operation.
"""

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from bots.flows import functional_prompts as fp
from bots.foundation import base
from bots.foundation.openai_bots import ChatGPT_Bot, _cached_prompt_tokens
from bots.observability.callbacks import BotCallbacks
from bots.observability.cost_calculator import calculate_cost
from bots.testing.mock_bot import MockBot


class Recorder(BotCallbacks):
    """Records every callback as (event, first argument, metadata). Safe to call from threads."""

    def __init__(self):
        self.events = []
        self._lock = threading.Lock()

    def _add(self, event, subject=None, metadata=None):
        with self._lock:
            self.events.append((event, subject, metadata))

    def names(self):
        return [event for event, _, _ in self.events]

    def on_respond_start(self, prompt, metadata=None):
        self._add("respond_start", prompt, metadata)

    def on_respond_complete(self, response, metadata=None):
        self._add("respond_complete", response, metadata)

    def on_respond_error(self, error, metadata=None):
        self._add("respond_error", error, metadata)

    def on_api_call_start(self, metadata=None):
        self._add("api_call_start", None, metadata)

    def on_api_call_complete(self, metadata=None):
        self._add("api_call_complete", None, metadata)

    def on_api_call_error(self, error, metadata=None):
        self._add("api_call_error", error, metadata)

    def on_step_start(self, step_name, metadata=None):
        self._add("step_start", step_name, metadata)

    def on_step_complete(self, step_name, metadata=None):
        self._add("step_complete", step_name, metadata)

    def on_step_error(self, step_name, error, metadata=None):
        self._add("step_error", step_name, metadata)


def _openai_response(prompt_tokens=1000, completion_tokens=50, cached=None, content="hi"):
    usage = SimpleNamespace(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=prompt_tokens + completion_tokens,
    )
    if cached is not None:
        usage.prompt_tokens_details = SimpleNamespace(cached_tokens=cached)
    message = SimpleNamespace(content=content, role="assistant", tool_calls=None)
    response = MagicMock()
    response.usage = usage
    response.choices = [SimpleNamespace(message=message)]
    response.model_dump.return_value = {}
    return response


def _openai_bot(create, **kwargs):
    bot = ChatGPT_Bot(api_key="test-key", autosave=False, enable_tracing=False, **kwargs)
    bot.mailbox.client = MagicMock()
    bot.mailbox.client.chat.completions.create = create
    return bot


# --- API call and step callbacks ----------------------------------------------------


def test_api_call_start_and_steps_fire_in_order():
    recorder = Recorder()
    bot = _openai_bot(MagicMock(return_value=_openai_response()), callbacks=recorder)

    bot.respond("hello")

    assert recorder.names() == [
        "respond_start",
        "api_call_start",
        "step_start",  # build_messages
        "step_complete",
        "step_start",  # process_response
        "step_complete",
        "api_call_complete",
        "respond_complete",
    ]
    steps = [subject for event, subject, _ in recorder.events if event == "step_start"]
    assert steps == ["build_messages", "process_response"]
    start_meta = next(meta for event, _, meta in recorder.events if event == "api_call_start")
    assert start_meta["provider"] == "openai"
    assert start_meta["model"] == bot.model_engine.value
    done = [meta for event, _, meta in recorder.events if event == "step_complete"]
    assert all(meta["duration"] >= 0 for meta in done)


def test_api_call_error_fires_when_the_request_fails():
    recorder = Recorder()
    boom = RuntimeError("provider down")
    bot = _openai_bot(MagicMock(side_effect=boom), callbacks=recorder)

    with pytest.raises(RuntimeError, match="provider down"):
        bot.respond("hello")

    errors = [(subject, meta) for event, subject, meta in recorder.events if event == "api_call_error"]
    assert len(errors) == 1
    assert errors[0][0] is boom
    assert errors[0][1]["provider"] == "openai"
    assert "api_call_complete" not in recorder.names()
    assert recorder.names()[-1] == "respond_error"


def test_step_error_fires_when_a_step_fails():
    recorder = Recorder()
    bot = MockBot(callbacks=recorder)

    with patch.object(bot.mailbox, "process_response", side_effect=ValueError("bad reply")):
        with pytest.raises(ValueError, match="bad reply"):
            bot.respond("hello")

    failed = [subject for event, subject, _ in recorder.events if event == "step_error"]
    assert failed == ["process_response"]


def test_execute_tools_step_wraps_tool_runs():
    recorder = Recorder()
    bot = MockBot(callbacks=recorder)

    def ping() -> str:
        """Ping."""
        return "pong"

    bot.add_tools(ping)
    bot.queue_tool_calls([{"name": "ping", "parameters": {}}])

    bot.respond("use the tool")

    steps = [(subject, meta) for event, subject, meta in recorder.events if event == "step_start"]
    assert ("execute_tools", {"tool_count": 1}) in steps


def test_a_failing_callback_does_not_break_the_bot():
    class Broken(BotCallbacks):
        def on_api_call_start(self, metadata=None):
            raise RuntimeError("observer bug")

        def on_step_start(self, step_name, metadata=None):
            raise RuntimeError("observer bug")

    bot = MockBot(callbacks=Broken())

    assert isinstance(bot.respond("hello"), str)


# --- callbacks inside parallel flows -------------------------------------------------


def test_par_branch_copies_report_to_the_bots_callbacks():
    recorder = Recorder()
    bot = MockBot(callbacks=recorder)

    responses, nodes = fp.par_branch(bot, ["first", "second"])

    assert all(r is not None for r in responses)
    started = sorted(subject for event, subject, _ in recorder.events if event == "respond_start")
    assert started == ["first", "second"]
    assert recorder.names().count("api_call_start") == 2


def test_par_branch_while_copies_report_to_the_bots_callbacks():
    recorder = Recorder()
    bot = MockBot(callbacks=recorder)

    fp.par_branch_while(bot, ["first", "second"], stop_condition=lambda b: True)

    started = sorted(subject for event, subject, _ in recorder.events if event == "respond_start")
    assert started == ["first", "second"]


def test_parallel_copies_keep_the_bot_id():
    bot = MockBot()
    bot.bot_id = "fleet-7"
    seen = []

    def stop(branch_bot):
        seen.append(branch_bot.bot_id)
        return True

    fp.par_branch_while(bot, ["first", "second"], stop_condition=stop)

    assert seen == ["fleet-7", "fleet-7"]


# --- response time and message building metrics --------------------------------------


def test_response_time_is_recorded_for_a_successful_respond():
    bot = MockBot()
    bot.bot_id = "bot-a"

    with patch.object(base.metrics, "record_response_time") as record:
        bot.respond("hello")

    assert record.call_count == 1
    args, kwargs = record.call_args
    assert args[0] >= 0  # duration
    assert args[1] == bot.model_engine.provider
    assert args[2] == bot.model_engine.value
    assert kwargs == {"success": True, "bot_id": "bot-a"}


def test_response_time_is_recorded_for_a_failed_respond():
    bot = _openai_bot(MagicMock(side_effect=RuntimeError("down")))

    with patch.object(base.metrics, "record_response_time") as record:
        with pytest.raises(RuntimeError):
            bot.respond("hello")

    assert record.call_args.kwargs == {"success": False, "bot_id": None}


def test_message_building_duration_is_recorded():
    bot = _openai_bot(MagicMock(return_value=_openai_response()))

    with patch.object(base.metrics, "record_message_building") as record:
        bot.respond("hello")

    assert record.call_count == 1
    args, kwargs = record.call_args
    assert args[0] >= 0
    assert args[1:] == ("openai", bot.model_engine.value)
    assert kwargs == {"bot_id": None}


# --- bot_id ----------------------------------------------------------------------------


def test_bots_have_no_bot_id_by_default_and_record_globally():
    bot = _openai_bot(MagicMock(return_value=_openai_response()))
    assert bot.bot_id is None

    with patch("bots.foundation.openai_bots.metrics") as metrics:
        bot.respond("hello")

    assert metrics.record_tokens.call_args.kwargs["bot_id"] is None


def test_openai_bot_passes_its_bot_id_to_every_metric():
    bot = _openai_bot(MagicMock(return_value=_openai_response()))
    bot.bot_id = "bot-a"

    with patch("bots.foundation.openai_bots.metrics") as metrics:
        bot.respond("hello")

    assert metrics.record_tokens.call_args.kwargs["bot_id"] == "bot-a"
    assert metrics.record_cost.call_args.kwargs["bot_id"] == "bot-a"
    assert metrics.record_api_call.call_args.kwargs["bot_id"] == "bot-a"


def test_tool_metrics_carry_the_bot_id():
    from bots.foundation.anthropic_bots import AnthropicBot

    bot = AnthropicBot(api_key="test-key", autosave=False, enable_tracing=False)
    bot.bot_id = "bot-a"

    def ping() -> str:
        """Ping."""
        return "pong"

    bot.add_tools(ping)
    bot.tool_handler.requests = [{"type": "tool_use", "id": "t1", "name": "ping", "input": {}}]

    with patch.object(base.metrics, "record_tool_execution") as record:
        bot.tool_handler.exec_requests()

    assert record.call_count == 1
    assert record.call_args.kwargs == {"success": True, "bot_id": "bot-a"}


def test_bot_id_survives_save_and_load(tmp_path):
    bot = MockBot()
    bot.bot_id = "bot-a"

    loaded = base.Bot.load(bot.save(str(tmp_path / "with_id.bot")))

    assert loaded.bot_id == "bot-a"


def test_per_bot_totals_follow_the_bot_id():
    from bots.observability import metrics

    metrics.reset_metrics()
    try:
        bot = _openai_bot(MagicMock(return_value=_openai_response(prompt_tokens=1000, completion_tokens=50, cached=400)))
        bot.bot_id = "bot-a"
        other = _openai_bot(MagicMock(return_value=_openai_response(prompt_tokens=10, completion_tokens=5)))

        bot.respond("hello")
        other.respond("hello")

        assert metrics.get_bot_tokens("bot-a") == {"input": 600, "output": 50, "cached": 400, "total": 1050}
        assert metrics.get_bot_cost("bot-a") > 0
        assert metrics.get_all_bot_ids() == ["bot-a"]
    finally:
        metrics.reset_metrics()


# --- cached tokens: OpenAI -------------------------------------------------------------


def test_cached_prompt_tokens_reads_the_details_field():
    usage = SimpleNamespace(prompt_tokens=1000, prompt_tokens_details=SimpleNamespace(cached_tokens=400))
    assert _cached_prompt_tokens(usage) == 400
    assert _cached_prompt_tokens(SimpleNamespace(prompt_tokens=1000, prompt_tokens_details={"cached_tokens": 300})) == 300


@pytest.mark.parametrize(
    "usage",
    [
        SimpleNamespace(prompt_tokens=1000),
        SimpleNamespace(prompt_tokens=1000, prompt_tokens_details=None),
        SimpleNamespace(prompt_tokens=1000, prompt_tokens_details=SimpleNamespace(cached_tokens=None)),
        MagicMock(),
    ],
)
def test_cached_prompt_tokens_is_zero_when_not_reported(usage):
    assert _cached_prompt_tokens(usage) == 0


def test_cached_prompt_tokens_never_exceeds_the_prompt():
    usage = SimpleNamespace(prompt_tokens=100, prompt_tokens_details=SimpleNamespace(cached_tokens=500))
    assert _cached_prompt_tokens(usage) == 100


def test_openai_prices_cached_tokens_at_the_cache_rate():
    bot = _openai_bot(MagicMock(return_value=_openai_response(prompt_tokens=1000, completion_tokens=50, cached=400)))
    model = bot.model_engine.value

    with patch("bots.foundation.openai_bots.metrics") as metrics:
        bot.respond("hello")

    tokens = metrics.record_tokens.call_args
    assert tokens.args == (600, 50)
    assert tokens.kwargs["cached_tokens"] == 400
    expected = calculate_cost("openai", model, input_tokens=600, output_tokens=50, cache_read_tokens=400)
    undiscounted = calculate_cost("openai", model, input_tokens=1000, output_tokens=50)
    assert metrics.record_cost.call_args.args[0] == pytest.approx(expected)
    assert expected < undiscounted


def test_openai_without_cache_details_costs_the_same_as_before():
    bot = _openai_bot(MagicMock(return_value=_openai_response(prompt_tokens=1000, completion_tokens=50)))
    model = bot.model_engine.value

    with patch("bots.foundation.openai_bots.metrics") as metrics:
        bot.respond("hello")

    assert metrics.record_tokens.call_args.args == (1000, 50)
    assert metrics.record_tokens.call_args.kwargs["cached_tokens"] == 0
    assert metrics.record_cost.call_args.args[0] == pytest.approx(calculate_cost("openai", model, 1000, 50))


def test_openai_error_operation_is_api_call_not_the_model_name():
    bot = _openai_bot(MagicMock(side_effect=RuntimeError("down")))

    with patch("bots.foundation.openai_bots.metrics") as metrics:
        with pytest.raises(RuntimeError):
            bot.respond("hello")

    kwargs = metrics.record_error.call_args.kwargs
    assert kwargs["operation"] == "api_call"
    assert kwargs["error_type"] == "RuntimeError"
    assert kwargs["provider"] == "openai"


# --- cached tokens: Gemini --------------------------------------------------------------


def _gemini_bot(usage):
    gemini_bots = pytest.importorskip("bots.foundation.gemini_bots")
    bot = gemini_bots.GeminiBot(api_key="test-key", autosave=False, enable_tracing=False)
    response = MagicMock()
    response.usage_metadata = usage
    part = SimpleNamespace(text="hi", function_call=None)
    response.candidates = [SimpleNamespace(content=SimpleNamespace(parts=[part]))]
    response.text = "hi"
    response.function_calls = None
    bot.mailbox.client = MagicMock()
    bot.mailbox.client.models.generate_content.return_value = response
    return bot


def test_gemini_prices_cached_tokens_at_the_cache_rate():
    usage = SimpleNamespace(prompt_token_count=1000, candidates_token_count=50, cached_content_token_count=400)
    bot = _gemini_bot(usage)
    bot.bot_id = "gem-1"
    model = bot.model_engine.value

    with patch("bots.foundation.gemini_bots.metrics") as metrics:
        bot.mailbox.send_message(bot)

    tokens = metrics.record_tokens.call_args
    assert tokens.args == (600, 50)
    assert tokens.kwargs["cached_tokens"] == 400
    assert tokens.kwargs["bot_id"] == "gem-1"
    expected = calculate_cost("google", model, input_tokens=600, output_tokens=50, cache_read_tokens=400)
    assert metrics.record_cost.call_args.args[0] == pytest.approx(expected)
    assert expected < calculate_cost("google", model, input_tokens=1000, output_tokens=50)
    assert metrics.record_cost.call_args.kwargs["bot_id"] == "gem-1"


@pytest.mark.parametrize("cached", [None, "missing"])
def test_gemini_without_cached_count_costs_the_same_as_before(cached):
    usage = SimpleNamespace(prompt_token_count=1000, candidates_token_count=50)
    if cached is None:
        usage.cached_content_token_count = None
    bot = _gemini_bot(usage)
    model = bot.model_engine.value

    with patch("bots.foundation.gemini_bots.metrics") as metrics:
        bot.mailbox.send_message(bot)

    assert metrics.record_tokens.call_args.args == (1000, 50)
    assert metrics.record_tokens.call_args.kwargs["cached_tokens"] == 0
    assert metrics.record_cost.call_args.args[0] == pytest.approx(calculate_cost("google", model, 1000, 50))


def test_google_cache_reads_cost_ten_percent_of_input():
    # ai.google.dev/gemini-api/docs/pricing: context caching price is 10% of the input price.
    full = calculate_cost("google", "gemini-2.5-flash-lite", 1_000_000, 0)
    cached = calculate_cost("google", "gemini-2.5-flash-lite", 0, 0, cache_read_tokens=1_000_000)
    assert cached == pytest.approx(full * 0.10)
