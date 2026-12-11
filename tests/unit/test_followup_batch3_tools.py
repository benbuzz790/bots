"""Batch 3 follow-up fixes in bots/foundation (tool execution and tool loading).

- Ctrl+C that arrives after the tools ran but before their results are stored still
  leaves a result for every tool call, in all three providers.
- A handler's per-index record lets the results be rebuilt when Ctrl+C arrives before
  exec_requests() publishes them.
- A bot built with enable_tracing=False emits no tool spans.
- Loading tools from a file looks at top-level definitions only, so a nested def that
  shares its name with an imported function does not get that function tagged.

No network: provider clients are replaced, and every bot gets an explicit dummy key.
"""

import json
import textwrap
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from google.genai import types

import bots.foundation.base as base
from bots.foundation.anthropic_bots import AnthropicBot, AnthropicToolHandler
from bots.foundation.gemini_bots import GeminiBot
from bots.foundation.openai_bots import ChatGPT_Bot

CANCELLED = "Cancelled by user (Ctrl+C)"

RAN: list = []


def tool_a() -> str:
    """Tool A."""
    RAN.append("a")
    return "a done"


def tool_b() -> str:
    """Tool B."""
    RAN.append("b")
    return "b done"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    RAN.clear()
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)


def _interrupt_first_store(monkeypatch, node_class):
    """Make the first _add_tool_results call on node_class raise KeyboardInterrupt.

    That is Ctrl+C arriving after the tools finished, at the moment their results are
    about to be stored. Later calls go through.
    """
    original = node_class._add_tool_results
    state = {"calls": 0}

    def flaky(self, results, *args, **kwargs):
        state["calls"] += 1
        if state["calls"] == 1:
            raise KeyboardInterrupt
        return original(self, results, *args, **kwargs)

    monkeypatch.setattr(node_class, "_add_tool_results", flaky)
    return state


# --- Anthropic (Bot._cvsn_respond) -----------------------------------------------------


def _anthropic_response(blocks):
    return SimpleNamespace(
        content=blocks,
        role="assistant",
        stop_reason="tool_use",
        usage=SimpleNamespace(input_tokens=1, output_tokens=1, cache_creation_input_tokens=0, cache_read_input_tokens=0),
    )


def _tool_use(call_id, name):
    block = SimpleNamespace(type="tool_use", id=call_id, name=name, input={})
    block.model_dump = lambda: {"type": "tool_use", "id": call_id, "name": name, "input": {}}
    return block


class _FakeAnthropic:
    def __init__(self, responses):
        self._responses = responses
        self.messages = self

    def create(self, **kwargs):
        return self._responses.pop(0)


@pytest.mark.parametrize("tracing", [True, False])
def test_anthropic_interrupt_after_tools_before_results_are_stored(monkeypatch, tracing):
    bot = AnthropicBot(api_key="test-key", autosave=False, enable_tracing=tracing)
    bot.add_tools(tool_a, tool_b)
    response = _anthropic_response(
        [SimpleNamespace(type="text", text="working"), _tool_use("u1", "tool_a"), _tool_use("u2", "tool_b")]
    )
    _interrupt_first_store(monkeypatch, type(bot.conversation))

    with patch("bots.foundation.anthropic_bots.anthropic.Anthropic", lambda **k: _FakeAnthropic([response])):
        with pytest.raises(KeyboardInterrupt):
            bot.respond("go")

    assert RAN == ["a", "b"]
    calls_node = bot.conversation
    assert [c["id"] for c in calls_node.tool_calls] == ["u1", "u2"]
    stored = {r["tool_use_id"]: str(r["content"]) for r in calls_node.pending_results}
    # Both tools finished, so both keep their real results: nothing is cancelled or lost.
    assert set(stored) == {"u1", "u2"}
    assert "a done" in stored["u1"]
    assert "b done" in stored["u2"]


# --- OpenAI (tool rounds in the mailbox) ------------------------------------------------


def _openai_call(call_id, name):
    return SimpleNamespace(id=call_id, type="function", function=SimpleNamespace(name=name, arguments="{}"))


def _openai_response(content, calls=None):
    message = SimpleNamespace(content=content, role="assistant", tool_calls=calls or None)
    response = MagicMock()
    response.usage = SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2)
    response.choices = [SimpleNamespace(message=message)]
    response.model_dump.return_value = {}
    return response


def test_openai_interrupt_after_tools_before_results_are_stored(monkeypatch):
    bot = ChatGPT_Bot(api_key="test-key", autosave=False, enable_tracing=False)
    bot.add_tools(tool_a, tool_b)
    bot.mailbox.client = MagicMock()
    bot.mailbox.client.chat.completions.create = MagicMock(
        side_effect=[
            _openai_response(None, [_openai_call("c1", "tool_a"), _openai_call("c2", "tool_b")]),
            _openai_response("done"),
        ]
    )
    _interrupt_first_store(monkeypatch, type(bot.conversation))

    with pytest.raises(KeyboardInterrupt):
        bot.respond("go")

    assert RAN == ["a", "b"]
    calls_node = bot.conversation
    assert [c["id"] for c in calls_node.tool_calls] == ["c1", "c2"]
    stored = {r["tool_call_id"]: r["content"] for r in calls_node.tool_results}
    assert set(stored) == {"c1", "c2"}
    assert "a done" in stored["c1"]
    assert "b done" in stored["c2"]


# --- Gemini (tool rounds in the mailbox) ------------------------------------------------


class _FakeGeminiClient:
    def __init__(self, responses):
        self._responses = list(responses)
        self.models = self

    def generate_content(self, model, contents, config):
        return self._responses.pop(0)


def test_gemini_interrupt_after_tools_before_results_are_stored(monkeypatch):
    two_calls = types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(function_call=types.FunctionCall(name="tool_a", args={})),
                        types.Part(function_call=types.FunctionCall(name="tool_b", args={})),
                    ],
                )
            )
        ]
    )
    bot = GeminiBot(api_key="test-key", autosave=False, enable_tracing=False)
    bot.add_tools(tool_a, tool_b)
    bot.mailbox.client = _FakeGeminiClient([two_calls])
    _interrupt_first_store(monkeypatch, type(bot.conversation))

    with pytest.raises(KeyboardInterrupt):
        bot.respond("go")

    assert RAN == ["a", "b"]
    calls_node = bot.conversation
    assert len(calls_node.tool_calls) == 2
    stored = {r["functionResponse"]["name"]: json.dumps(r["functionResponse"]["response"]) for r in calls_node.tool_results}
    assert set(stored) == {"tool_a", "tool_b"}
    assert "a done" in stored["tool_a"]
    assert "b done" in stored["tool_b"]


# --- the handler's own record ------------------------------------------------------------


def test_results_are_rebuilt_from_the_record_when_not_yet_published():
    """Ctrl+C after the tool loop but before exec_requests() set handler.results."""
    handler = AnthropicToolHandler()
    handler.requests = [
        {"type": "tool_use", "id": "t1", "name": "tool_a", "input": {}},
        {"type": "tool_use", "id": "t2", "name": "tool_b", "input": {}},
    ]
    finished = handler.generate_response_schema(handler.requests[0], "a done")
    handler._recorded = {0: finished}
    handler.results = []
    node = SimpleNamespace(tool_calls=list(handler.requests), stored=[])
    node._add_tool_results = lambda results: node.stored.extend(results)

    handler.store_interrupted_results(node)

    by_id = {r["tool_use_id"]: str(r["content"]) for r in node.stored}
    assert "a done" in by_id["t1"]  # the finished tool keeps its result
    assert by_id["t2"] == CANCELLED  # the other call is cancelled, not left unanswered
    assert handler.results == node.stored


def test_exec_requests_for_stores_results_on_the_calling_node():
    handler = AnthropicToolHandler()
    handler.function_map["tool_a"] = tool_a
    handler.requests = [{"type": "tool_use", "id": "t1", "name": "tool_a", "input": {}}]
    node = SimpleNamespace(tool_calls=list(handler.requests), stored=[])
    node._add_tool_results = lambda results: node.stored.extend(results)

    results = handler.exec_requests_for(node)

    assert results == node.stored
    assert "a done" in str(results[0]["content"])


# --- enable_tracing=False: no tool spans ---------------------------------------------------


class _SpanRecorder:
    """Stands in for the module tracer; records the name of every span started."""

    def __init__(self):
        self.names = []

    def start_as_current_span(self, name, *args, **kwargs):
        self.names.append(name)
        span = MagicMock()
        span.__enter__ = lambda s: s
        span.__exit__ = lambda s, *a: False
        return span


@pytest.mark.parametrize("enabled", [False, True])
def test_tool_spans_follow_the_bots_tracing_setting(monkeypatch, enabled):
    recorder = _SpanRecorder()
    monkeypatch.setattr(base, "tracer", recorder)
    monkeypatch.setattr(base, "TRACING_AVAILABLE", True)
    handler = AnthropicToolHandler()
    handler.function_map["tool_a"] = tool_a
    handler.bot = SimpleNamespace(callbacks=None, _tracing_enabled=enabled, bot_id=None)
    handler.requests = [{"type": "tool_use", "id": "t1", "name": "tool_a", "input": {}}]

    handler.exec_requests()

    assert RAN == ["a"]
    if enabled:
        assert recorder.names == ["tools.execute_all", "tool.tool_a"]
    else:
        assert recorder.names == []


def test_bot_with_tracing_off_emits_no_spans_at_all(monkeypatch):
    recorder = _SpanRecorder()
    monkeypatch.setattr(base, "tracer", recorder)
    monkeypatch.setattr(base, "TRACING_AVAILABLE", True)
    bot = AnthropicBot(api_key="test-key", autosave=False, enable_tracing=False)
    bot.add_tools(tool_a)
    response = _anthropic_response([SimpleNamespace(type="text", text="working"), _tool_use("u1", "tool_a")])

    with patch("bots.foundation.anthropic_bots.anthropic.Anthropic", lambda **k: _FakeAnthropic([response])):
        bot.respond("go")

    assert RAN == ["a"]
    assert recorder.names == []


def test_handler_without_a_bot_follows_global_tracing(monkeypatch):
    recorder = _SpanRecorder()
    monkeypatch.setattr(base, "tracer", recorder)
    monkeypatch.setattr(base, "TRACING_AVAILABLE", True)
    handler = AnthropicToolHandler()
    handler.function_map["tool_a"] = tool_a
    handler.requests = [{"type": "tool_use", "id": "t1", "name": "tool_a", "input": {}}]

    handler.exec_requests()

    assert recorder.names == ["tools.execute_all", "tool.tool_a"]


# --- tools from a file: top-level definitions only ---------------------------------------


def test_nested_def_does_not_tag_an_imported_function_of_the_same_name(tmp_path, monkeypatch):
    helper = tmp_path / "batch3_shared_helpers.py"
    helper.write_text(textwrap.dedent('''
        def shared_tool() -> str:
            """A tool that lives in another module."""
            return "shared"
        '''))
    tools_file = tmp_path / "batch3_tools.py"
    tools_file.write_text(textwrap.dedent('''
        from batch3_shared_helpers import shared_tool


        def local_tool() -> str:
            """A tool declared in this file."""

            def shared_tool() -> str:
                """A nested helper that happens to share the imported name."""
                return "nested"

            return shared_tool()
        '''))
    monkeypatch.syspath_prepend(str(tmp_path))
    import importlib

    shared_module = importlib.import_module("batch3_shared_helpers")

    handler = AnthropicToolHandler()
    handler._add_tools_from_file(str(tools_file))

    assert "local_tool" in handler.function_map
    assert handler.function_map["local_tool"]() == "nested"
    # The imported function is not this file's tool, and the real object stays untouched.
    assert "shared_tool" not in handler.function_map
    assert not hasattr(shared_module.shared_tool, "__module_context__")
