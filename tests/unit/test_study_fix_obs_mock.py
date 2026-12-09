"""Regression tests for bots/testing/mock_bot.py fixes found in the study.

- MockMailbox could never return tool calls, so the tool loop never ran.
- Functions added with add_mock_tool were never called.
- Response patterns went through str.format, so JSON braces raised.
- Unknown model strings silently became GPT4.
"""

import warnings

import pytest

from bots.foundation.base import Engines
from bots.testing.mock_bot import MockBot


def test_scripted_tool_call_runs_real_mock_tool_through_respond():
    bot = MockBot()
    calls = []

    def add_numbers(x, y):
        calls.append((x, y))
        return x + y

    bot.add_mock_tool("add_numbers", add_numbers)
    bot.queue_tool_calls([{"name": "add_numbers", "parameters": {"x": 2, "y": 3}}])
    bot.set_response_pattern("Using a tool")

    bot.respond("please add")

    assert calls == [(2, 3)]
    assert bot.conversation.tool_calls[0]["name"] == "add_numbers"
    # Results wait on the assistant node and move to the next user turn
    pending = bot.conversation.pending_results
    assert pending, "tool result should be recorded on the conversation"
    assert pending[0]["content"] == "5"

    bot.respond("thanks")
    user_node = bot.conversation.parent
    assert user_node.role == "user"
    assert user_node.tool_results[0]["content"] == "5"


def test_scripted_tool_calls_are_fifo_and_one_shot():
    bot = MockBot()
    bot.add_mock_tool("ping", lambda: "pong")
    bot.queue_tool_calls([{"name": "ping", "parameters": {}}])

    bot.respond("first")
    assert len(bot.get_tool_call_history()) == 1
    first_id = bot.conversation.tool_calls[0]["id"]
    assert first_id

    bot.respond("second")  # queue empty now: no tool call
    assert len(bot.get_tool_call_history()) == 1


def test_docstring_calculate_example_computes():
    bot = MockBot()
    bot.add_mock_tool("calculate", lambda x, y: x + y)
    bot.tool_handler.add_request({"name": "calculate", "parameters": {"x": 5, "y": 7}})
    results = bot.tool_handler.exec_requests()
    assert results[0]["content"] == "12"


def test_mock_tool_exception_becomes_error_result():
    bot = MockBot()

    def boom():
        raise RuntimeError("kaput")

    bot.add_mock_tool("boom", boom)
    bot.tool_handler.add_request({"name": "boom", "parameters": {}})
    results = bot.tool_handler.exec_requests()
    assert results[0]["status"] == "error"
    assert "kaput" in results[0]["content"]


def test_set_tool_response_still_takes_priority():
    bot = MockBot()
    bot.add_mock_tool("calculate", lambda x, y: x + y)
    bot.set_tool_response("calculate", 42)
    bot.tool_handler.add_request({"name": "calculate", "parameters": {"x": 1, "y": 1}})
    results = bot.tool_handler.exec_requests()
    assert results[0]["content"] == "42"


def test_json_brace_pattern_does_not_raise():
    bot = MockBot()
    bot.set_response_pattern('{"answer": "{user_input}"}')
    response = bot.respond("hi")
    assert response == '{"answer": "hi"}'


def test_plain_format_pattern_still_works():
    bot = MockBot()
    bot.set_response_pattern("You said {user_input} (call {call_count})")
    assert bot.respond("hello") == "You said hello (call 0)"


def test_unknown_model_string_warns():
    with pytest.warns(UserWarning, match="not-a-real-model"):
        bot = MockBot(model_engine="not-a-real-model")
    assert bot.model_engine == Engines.GPT4


def test_known_model_does_not_warn():
    with warnings.catch_warnings():
        warnings.simplefilter("error", UserWarning)
        MockBot(model_engine=Engines.GPT4O)
