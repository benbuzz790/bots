"""Regression tests for OpenAI provider bugs found in the repo study.

- Tool calls after the first round were lost (requests cleared, never re-extracted)
  and the recursion had no limit.
- ChatGPT_Bot ignored the api_key argument when building its mailbox.
- max_tokens is deprecated (and rejected by reasoning models); use max_completion_tokens.

No network: the mailbox's send_message / client are replaced with stubs.
"""

import json
from types import SimpleNamespace

import pytest

from bots.foundation.openai_bots import ChatGPT_Bot, OpenAIMailbox


def _call(call_id, name="probe_tool", args=None):
    return SimpleNamespace(
        id=call_id,
        type="function",
        function=SimpleNamespace(name=name, arguments=json.dumps(args or {"x": call_id})),
    )


def _resp(content, calls=None):
    message = SimpleNamespace(content=content, role="assistant", tool_calls=calls or None)
    resp = SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None)
    resp.model_dump = lambda: {"content": content}
    return resp


def probe_tool(x: str) -> str:
    """Return the argument it was given."""
    return f"got {x}"


@pytest.fixture
def bot(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-env")
    b = ChatGPT_Bot(api_key="sk-test", model_engine="gpt-4", autosave=False)
    b.add_tools(probe_tool)
    calls = []

    def counting_tool(x: str) -> str:
        calls.append(x)
        return f"got {x}"

    b.tool_handler.function_map["probe_tool"] = counting_tool
    return b, calls


def _script(bot, responses):
    it = iter(responses)
    sent = []

    def send_message(_bot):
        sent.append(1)
        return next(it)

    bot.mailbox.send_message = send_message
    return sent


def test_multi_round_tool_calls_each_execute_once(bot):
    b, calls = bot
    _script(b, [_resp("first", [_call("a")]), _resp("second", [_call("b")]), _resp("done")])

    text = b.respond("go")

    assert text == "done"
    assert calls == ["a", "b"], f"each tool call should run exactly once, got {calls}"
    # Both tool calls must be recorded in the conversation with their results.
    node, recorded_calls, recorded_results = b.conversation, [], []
    while node is not None:
        recorded_calls += [c["id"] for c in (node.tool_calls or [])]
        recorded_results += node.tool_results or []
        node = node.parent
    assert sorted(recorded_calls) == ["a", "b"]
    assert len(recorded_results) == 2


def test_tool_rounds_are_bounded(bot):
    b, calls = bot
    limit = OpenAIMailbox.MAX_TOOL_ROUNDS
    responses = [_resp("again", [_call(f"c{i}")]) for i in range(limit + 5)]
    sent = _script(b, responses)

    b.respond("go")

    # One initial send plus at most MAX_TOOL_ROUNDS follow-ups.
    assert len(sent) <= limit + 1
    assert len(calls) == len(set(calls)), "no tool call may run twice"


def test_api_key_argument_reaches_mailbox(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    b = ChatGPT_Bot(api_key="sk-explicit", model_engine="gpt-4", autosave=False)
    assert b.mailbox.api_key == "sk-explicit"


def test_send_uses_max_completion_tokens(bot):
    b, _ = bot
    captured = {}

    def create(**kwargs):
        captured.update(kwargs)
        return _resp("ok")

    b.mailbox.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    b.mailbox.send_message(b)

    assert captured.get("max_completion_tokens") == b.max_tokens
    assert "max_tokens" not in captured
