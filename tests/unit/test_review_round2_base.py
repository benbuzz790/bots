"""Regression tests for the second CodeRabbit round on PR 271 (bots/foundation/base.py).

- Ctrl+C cancellations are built without parsing tool arguments.
- A tool that finished keeps its result even if Ctrl+C lands in a later callback,
  and no call is answered twice.
- Ctrl+C after the tool calls are on the node but before the tools start (e.g. in
  on_api_call_complete) cancels every call without running any.
- Source-only modules keep tools wrapped by an imported decorator that sets no
  __wrapped__, and still skip re-exported functions.
- Disk saves keep list/dict globals JSON can't write (via dill), and refuse to save
  when a tool reads a global that neither JSON nor dill can store.
- After a subagent graft, a save/load keeps the cursor on the calling assistant node,
  and the next reply sends the real pending result, not the subagent branch.

No network: provider clients are replaced, and every bot gets an explicit dummy key.
"""

import importlib
import json
import sys
import textwrap
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pytest

import bots.foundation.base as base
from bots.foundation.anthropic_bots import AnthropicBot, AnthropicToolHandler
from bots.foundation.openai_bots import OpenAIToolHandler

CANCELLED = "Cancelled by user (Ctrl+C)"


@pytest.fixture(params=["tracing", "plain"])
def exec_path(request, monkeypatch):
    """Run each exec_requests test through both the tracing and the plain loop."""
    if request.param == "plain":
        monkeypatch.setattr(base, "tracer", None)
    elif not (base.TRACING_AVAILABLE and base.tracer):
        pytest.skip("tracing not available")
    return request.param


def _openai_call(call_id, name, arguments):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}


# --- cancellations don't parse arguments ------------------------------------------


def test_cancellation_ignores_unparseable_arguments(exec_path):
    ran = []

    def first() -> str:
        """First tool."""
        ran.append("first")
        return "first done"

    def second() -> str:
        """Second tool."""
        raise KeyboardInterrupt

    handler = OpenAIToolHandler()
    # Straight into function_map: add_tool rebuilds functions from source, which drops closures.
    handler.function_map.update(first=first, second=second)
    handler.requests = [
        _openai_call("c1", "first", "{}"),
        _openai_call("c2", "second", "{}"),
        _openai_call("c3", "first", '{"incomplete": '),  # arguments that don't parse
    ]

    with pytest.raises(KeyboardInterrupt):
        handler.exec_requests()

    assert ran == ["first"]
    by_id = {r["tool_call_id"]: r["content"] for r in handler.results}
    assert [r["tool_call_id"] for r in handler.results] == ["c1", "c2", "c3"]
    assert "first done" in by_id["c1"]
    assert by_id["c2"] == CANCELLED
    assert by_id["c3"] == CANCELLED


# --- a finished tool keeps its result; nothing is answered twice --------------------


def test_finished_tool_keeps_result_when_callback_is_interrupted(exec_path):
    ran = []

    def edit_file() -> str:
        """Changes something, then returns."""
        ran.append("edit_file")
        return "edited"

    class Callbacks:
        def on_tool_start(self, *a, **k):
            pass

        def on_tool_complete(self, *a, **k):
            raise KeyboardInterrupt  # Ctrl+C while the UI shows the finished tool

        def on_tool_error(self, *a, **k):
            pass

    handler = AnthropicToolHandler()
    handler.function_map["edit_file"] = edit_file
    handler.bot = SimpleNamespace(callbacks=Callbacks())
    handler.requests = [
        {"type": "tool_use", "id": "t1", "name": "edit_file", "input": {}},
        {"type": "tool_use", "id": "t2", "name": "edit_file", "input": {}},
    ]

    with pytest.raises(KeyboardInterrupt):
        handler.exec_requests()

    assert ran == ["edit_file"]  # the second call never ran
    ids = [r["tool_use_id"] for r in handler.results]
    assert ids == ["t1", "t2"]  # one answer per call, in order
    assert "edited" in str(handler.results[0]["content"])
    assert handler.results[1]["content"] == CANCELLED


# --- Ctrl+C before the tools start --------------------------------------------------


def _anthropic_response(blocks):
    return SimpleNamespace(
        content=blocks,
        role="assistant",
        stop_reason="tool_use" if any(b.type == "tool_use" for b in blocks) else "end_turn",
        usage=SimpleNamespace(input_tokens=1, output_tokens=1, cache_creation_input_tokens=0, cache_read_input_tokens=0),
    )


def _text(text):
    return SimpleNamespace(type="text", text=text)


def _tool_use(call_id, name):
    block = SimpleNamespace(type="tool_use", id=call_id, name=name, input={})
    block.model_dump = lambda: {"type": "tool_use", "id": call_id, "name": name, "input": {}}
    return block


class _FakeAnthropic:
    """Stands in for anthropic.Anthropic; records each create() call."""

    def __init__(self, responses, calls):
        self._responses = responses
        self._calls = calls
        self.messages = self

    def create(self, **kwargs):
        self._calls.append(kwargs)
        return self._responses.pop(0)


@pytest.mark.parametrize("tracing", [True, False])
def test_interrupt_in_api_call_callback_cancels_every_call(tracing):
    ran = []

    def tool_a() -> str:
        """A."""
        ran.append("a")
        return "a"

    class Callbacks:
        def __getattr__(self, name):
            return lambda *a, **k: None

        def on_api_call_complete(self, *a, **k):
            raise KeyboardInterrupt

    bot = AnthropicBot(api_key="test-key", autosave=False, enable_tracing=tracing)
    bot.add_tools(tool_a)
    bot.callbacks = Callbacks()
    calls = []
    response = _anthropic_response([_text("using tools"), _tool_use("u1", "tool_a"), _tool_use("u2", "tool_a")])
    with patch("bots.foundation.anthropic_bots.anthropic.Anthropic", lambda **k: _FakeAnthropic([response], calls)):
        with pytest.raises(KeyboardInterrupt):
            bot.respond("go")

    assert ran == []
    calls_node = bot.conversation
    assert [c["id"] for c in calls_node.tool_calls] == ["u1", "u2"]
    pending = {r["tool_use_id"]: r["content"] for r in calls_node.pending_results}
    assert pending == {"u1": CANCELLED, "u2": CANCELLED}


# --- source-only modules: decorated local tools stay, re-exports don't ------------


def test_source_module_keeps_tool_wrapped_without_wrapped_attr(tmp_path, monkeypatch):
    helper = tmp_path / "round2_ext_helpers.py"
    helper.write_text(textwrap.dedent('''
        def plain_decorator(func):
            def wrapper(*args, **kwargs):
                return func(*args, **kwargs)
            wrapper.__name__ = func.__name__
            wrapper.__doc__ = func.__doc__
            return wrapper  # no functools.wraps, so no __wrapped__


        def shared_tool() -> str:
            """A tool that lives in another module."""
            return "shared"
        '''))
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "round2_ext_helpers", raising=False)

    source = textwrap.dedent('''
        from round2_ext_helpers import plain_decorator, shared_tool


        @plain_decorator
        def local_tool() -> str:
            """A tool declared here."""
            return "local"
        ''')
    module = ModuleType("round2_source_module")
    module.__source__ = source

    # importlib rather than an import statement: the module exists only in tmp_path,
    # and the install test's import scanner would take a statement for a dependency.
    round2_ext_helpers = importlib.import_module("round2_ext_helpers")

    handler = AnthropicToolHandler()
    handler._add_tools_from_module(module)

    assert "local_tool" in handler.function_map
    assert handler.function_map["local_tool"]() == "local"
    assert "shared_tool" not in handler.function_map
    assert not hasattr(round2_ext_helpers.shared_tool, "__module_context__")


# --- disk saves and non-JSON globals ------------------------------------------------


def _file_module(tmp_path, monkeypatch, name, body):
    path = tmp_path / f"{name}.py"
    path.write_text(textwrap.dedent(body))
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, name, raising=False)
    module = __import__(name)
    monkeypatch.setitem(sys.modules, name, module)
    return module


def test_save_keeps_non_json_container_global(tmp_path, monkeypatch):
    module = _file_module(
        tmp_path,
        monkeypatch,
        "round2_lookup_tool",
        '''
        LOOKUPS = [{1, 2}]


        def lookup() -> str:
            """Return the lookup table."""
            return str(sorted(LOOKUPS[0]))
        ''',
    )
    bot = AnthropicBot(api_key="test-key", autosave=False, enable_tracing=False)
    bot.add_tools(module.lookup)
    saved = bot.save(str(tmp_path / "lookup.bot"))

    loaded = AnthropicBot.load(saved, api_key="test-key")
    assert loaded.tool_handler.function_map["lookup"]() == "[1, 2]"


def test_save_refuses_when_a_tool_reads_an_unstorable_global(tmp_path, monkeypatch):
    module = _file_module(
        tmp_path,
        monkeypatch,
        "round2_gen_tool",
        '''
        GENS = [(i for i in range(3))]


        def first() -> str:
            """Read the generator."""
            return str(next(GENS[0]))
        ''',
    )
    bot = AnthropicBot(api_key="test-key", autosave=False, enable_tracing=False)
    bot.add_tools(module.first)
    target = tmp_path / "gen.bot"
    with pytest.raises(ValueError, match="GENS"):
        bot.save(str(target))


def test_save_drops_unstorable_global_no_tool_reads(tmp_path, monkeypatch):
    module = _file_module(
        tmp_path,
        monkeypatch,
        "round2_unused_gen_tool",
        '''
        UNUSED = [(i for i in range(3))]


        def hello() -> str:
            """Say hello."""
            return "hello"
        ''',
    )
    bot = AnthropicBot(api_key="test-key", autosave=False, enable_tracing=False)
    bot.add_tools(module.hello)
    saved = bot.save(str(tmp_path / "unused.bot"))
    with open(saved, encoding="utf-8") as f:
        data = json.load(f)
    for details in data["tool_handler"]["modules"].values():
        assert "UNUSED" not in details.get("globals", {})
    loaded = AnthropicBot.load(saved, api_key="test-key")
    assert loaded.tool_handler.function_map["hello"]() == "hello"


# --- subagent graft: pending result survives save/load and is sent next -----------


def test_pending_result_on_calling_node_survives_load_and_is_sent(tmp_path):
    bot = AnthropicBot(api_key="test-key", autosave=False, enable_tracing=False)
    user = bot.conversation._add_reply(role="user", content="main question")
    calling = user._add_reply(role="assistant", content="calling subagent")
    calling._add_tool_calls([{"type": "tool_use", "id": "call_1", "name": "subagent", "input": {}}])
    # The subagent's work, grafted below the calling node (it got a placeholder result).
    calling.pending_results = [{"type": "tool_result", "tool_use_id": "call_1", "content": "placeholder"}]
    sub_user = calling._add_reply(role="user", content="Task 1/1: sub task")
    sub_user._add_reply(role="assistant", content="sub answer")
    # The real result is pending on the calling node; the cursor stays there.
    calling._add_tool_results([{"type": "tool_result", "tool_use_id": "call_1", "content": "real subagent result"}])
    bot.conversation = calling

    saved = bot.save(str(tmp_path / "graft.bot"))
    loaded = AnthropicBot.load(saved, api_key="test-key")

    assert loaded.conversation.content == "calling subagent"
    assert [r["content"] for r in loaded.conversation.pending_results] == ["real subagent result"]
    assert len(loaded.conversation.replies) == 1  # the subagent branch is still attached

    calls = []
    reply = _anthropic_response([_text("main thread continues")])
    with patch("bots.foundation.anthropic_bots.anthropic.Anthropic", lambda **k: _FakeAnthropic([reply], calls)):
        assert loaded.respond("next") == "main thread continues"

    messages = calls[0]["messages"]
    texts = json.dumps(messages)
    assert "sub answer" not in texts and "Task 1/1" not in texts
    last_user = messages[-1]
    assert last_user["role"] == "user"
    results = [b for b in last_user["content"] if b.get("type") == "tool_result"]
    assert [(r["tool_use_id"], r["content"]) for r in results] == [("call_1", "real subagent result")]
    assert loaded.conversation.parent.parent.content == "calling subagent"
