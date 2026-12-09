"""Fixes from CodeRabbit's review of PR #273, in bots/foundation/base.py.

- Ctrl+C recovery uses the interrupted execution's own records, even after a tool ran a
  nested exec_requests on the same handler (a tool calling bot.respond()).
- Loading tools from a file skips async functions: exec_requests would not await them.
- The save check for unsaveable globals counts real global reads only, not attribute names.

No network: only the tool handler, nodes and module namespaces are used.
"""

import textwrap
import types

import pytest

import bots.foundation.base as base
from bots.foundation.anthropic_bots import AnthropicNode, AnthropicToolHandler

CANCELLED = "Cancelled by user (Ctrl+C)"


def _request(call_id: str, name: str) -> dict:
    return {"type": "tool_use", "id": call_id, "name": name, "input": {}}


def _calls_node(requests) -> AnthropicNode:
    root = AnthropicNode(content="", role="empty")
    node = root._add_reply(content="calling tools", role="assistant")
    node._add_tool_calls(requests)
    return node


def _results(node) -> list:
    """An assistant AnthropicNode holds its results as pending_results until a reply is added."""
    return list(node.tool_results) + list(getattr(node, "pending_results", []))


def _result_ids(node) -> list:
    return [r.get("tool_use_id") for r in _results(node)]


def _result_text(node, call_id: str) -> str:
    for result in _results(node):
        if result.get("tool_use_id") == call_id:
            return str(result.get("content"))
    raise AssertionError(f"no result for {call_id}")


def _register(handler, *funcs) -> None:
    """Put the functions straight into the function map (exec_requests needs nothing else).

    add_tool rebuilds a function from its source, which would drop these closures.
    """
    for func in funcs:
        handler.function_map[func.__name__] = func


# --- interrupt recovery after a nested execution -----------------------------------------


def test_recovery_after_nested_execution_answers_the_outer_calls():
    handler = AnthropicToolHandler()
    nested_requests = [_request("nested_1", "inner")]

    def outer_first() -> str:
        """Runs a nested exec_requests on the same handler, as bot.respond() inside a tool would."""
        handler.requests = nested_requests
        handler.exec_requests()
        return "outer first done"

    def outer_second() -> str:
        """Interrupted by Ctrl+C."""
        raise KeyboardInterrupt

    def inner() -> str:
        """The nested tool."""
        return "inner done"

    _register(handler, outer_first, outer_second, inner)

    outer_requests = [_request("outer_1", "outer_first"), _request("outer_2", "outer_second")]
    calls_node = _calls_node(outer_requests)
    handler.requests = outer_requests

    with pytest.raises(KeyboardInterrupt):
        handler.exec_requests_for(calls_node)

    ids = _result_ids(calls_node)
    assert sorted(ids) == ["outer_1", "outer_2"], ids
    assert "outer first done" in _result_text(calls_node, "outer_1")
    assert CANCELLED in _result_text(calls_node, "outer_2")


def test_recovery_after_nested_execution_and_interrupt_at_store():
    """Ctrl+C after the outer tools finished, while their results are being stored."""
    handler = AnthropicToolHandler()
    nested_requests = [_request("nested_1", "inner")]

    def outer_first() -> str:
        """Runs a nested exec_requests on the same handler."""
        handler.requests = nested_requests
        handler.exec_requests()
        return "outer first done"

    def inner() -> str:
        """The nested tool."""
        return "inner done"

    _register(handler, outer_first, inner)

    outer_requests = [_request("outer_1", "outer_first")]
    calls_node = _calls_node(outer_requests)
    handler.requests = outer_requests

    handler.exec_requests()
    handler.store_interrupted_results(calls_node)

    assert _result_ids(calls_node) == ["outer_1"]
    assert "outer first done" in _result_text(calls_node, "outer_1")


def test_recovery_before_any_tool_ran_cancels_every_call():
    handler = AnthropicToolHandler()
    requests = [_request("a", "missing_a"), _request("b", "missing_b")]
    calls_node = _calls_node(requests)
    handler.requests = requests

    handler.store_interrupted_results(calls_node)

    assert sorted(_result_ids(calls_node)) == ["a", "b"]
    assert all(CANCELLED in str(r.get("content")) for r in _results(calls_node))


# --- async functions are not registered from files -----------------------------------------


def test_add_tools_from_file_skips_async_functions(tmp_path):
    path = tmp_path / "async_tools.py"
    path.write_text(
        textwrap.dedent('''
            async def fetch() -> str:
                """Async tool: exec_requests cannot await it."""
                return "done"


            def plain() -> str:
                """A plain tool."""
                return "plain"
            '''),
        encoding="utf-8",
    )
    handler = AnthropicToolHandler()
    handler._add_tools_from_file(str(path))

    assert "plain" in handler.function_map
    assert "fetch" not in handler.function_map


# --- the save check counts real global reads only -----------------------------------------


def _namespace(source: str) -> dict:
    namespace: dict = {}
    exec(textwrap.dedent(source), namespace)
    return namespace


def test_attribute_name_is_not_a_global_read():
    namespace = _namespace("""
        DATA = {"a": 1}

        def tool() -> str:
            return str(DATA.items())
        """)
    names = base._globals_read_by_local_functions(namespace)
    assert "DATA" in names
    assert "items" not in names


def test_nested_function_global_read_is_found():
    namespace = _namespace("""
        def tool() -> str:
            def helper():
                return HIDDEN
            return str(helper)
        """)
    assert "HIDDEN" in base._globals_read_by_local_functions(namespace)


def test_save_ignores_an_unsaveable_global_that_shares_an_attribute_name():
    """A generator named items is not read by a tool that calls DATA.items()."""
    module = types.ModuleType("review273_items_module")
    exec(
        textwrap.dedent("""
            DATA = {"a": 1}
            items = (x for x in range(3))

            def tool() -> str:
                return str(DATA.items())
            """),
        module.__dict__,
    )
    handler = AnthropicToolHandler()
    serialized = handler._serialize_globals(module.__dict__)

    assert "items" not in serialized
    assert serialized["DATA"] == {"a": 1}


def test_save_still_refuses_an_unsaveable_global_a_tool_reads():
    module = types.ModuleType("review273_reads_module")
    exec(
        textwrap.dedent("""
            items = (x for x in range(3))

            def tool() -> str:
                return str(list(items))
            """),
        module.__dict__,
    )
    handler = AnthropicToolHandler()
    with pytest.raises(ValueError, match="items"):
        handler._serialize_globals(module.__dict__)


# --- a bot's last_metrics leaves out a nested bot's usage ---------------------------------


def test_last_metrics_excludes_usage_of_a_bot_run_inside_a_tool(monkeypatch):
    """Bot._call_api captures with owner=self: an inner bot's usage stays with the inner bot."""
    from types import SimpleNamespace

    from bots.observability import metrics

    if not base.METRICS_AVAILABLE or not base.metrics:
        pytest.skip("metrics unavailable")

    def make_bot(name, send):
        return SimpleNamespace(name=name, callbacks=None, model_engine=None, mailbox=SimpleNamespace(send_message=send))

    def inner_send(bot):
        metrics.record_tokens(7, 3, "anthropic", "test-model")
        return "inner reply"

    inner = make_bot("inner", inner_send)

    def outer_send(bot):
        metrics.record_tokens(100, 50, "anthropic", "test-model")
        base.Bot._call_api(inner)  # a tool in this call makes another bot respond
        return "outer reply"

    outer = make_bot("outer", outer_send)

    base.Bot._call_api(outer)

    assert outer._last_metrics["input_tokens"] == 100
    assert outer._last_metrics["output_tokens"] == 50
    assert inner._last_metrics["input_tokens"] == 7
