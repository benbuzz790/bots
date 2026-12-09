"""Regression tests for Anthropic provider bugs found in the repo study.

Covers: non-string tool results, empty text blocks, the tool_use cache check,
retrying only transient API errors, and cached tokens being counted twice.
No network: the Anthropic client is replaced with a Mock.
"""

from types import SimpleNamespace
from unittest.mock import Mock

import anthropic

try:  # anthropic SDK 2.x builds on httpx2; 1.x on httpx. Use whichever the SDK brought.
    import httpx2 as httpx
except ImportError:
    import httpx
import pytest

from bots.foundation import anthropic_bots
from bots.foundation.anthropic_bots import AnthropicBot, AnthropicToolHandler, CacheController
from bots.foundation.base import Engines

ENGINE = Engines.CLAUDE46_SONNET


def _status_error(cls, status):
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    response = httpx.Response(status, request=request)
    return cls(f"status {status}", response=response, body=None)


def _bot(monkeypatch, client):
    monkeypatch.setattr(anthropic, "Anthropic", Mock(return_value=client))
    monkeypatch.setattr(anthropic_bots.time, "sleep", lambda *_: None)
    bot = AnthropicBot(api_key="test-key", model_engine=ENGINE, autosave=False)
    bot.conversation = bot.conversation._add_reply(role="user", content="Hello")
    return bot


# (a) tool results must be strings or content-block lists


@pytest.mark.parametrize("output", [{"a": 1}, 42, None, ["x", "y"]])
def test_non_string_tool_output_is_stringified(output):
    schema = AnthropicToolHandler().generate_response_schema({"id": "t1"}, output)
    assert schema["content"] == str(output)


def test_string_and_block_list_tool_output_kept():
    handler = AnthropicToolHandler()
    assert handler.generate_response_schema({"id": "t1"}, "ok")["content"] == "ok"
    blocks = [{"type": "text", "text": "ok"}]
    assert handler.generate_response_schema({"id": "t1"}, blocks)["content"] == blocks


# (b) empty text blocks are rejected by the API


def _tool_turn_conversation():
    bot = AnthropicBot(api_key="test-key", model_engine=ENGINE, autosave=False)
    user = bot.conversation._add_reply(role="user", content="Hi")
    assistant = user._add_reply(role="assistant", content="")
    assistant._add_tool_calls([{"id": "t1", "name": "f", "input": {}}])
    follow_up = assistant._add_reply(role="user", content="   ")
    follow_up._add_tool_results([{"type": "tool_result", "tool_use_id": "t1", "content": "done"}])
    return follow_up


def test_build_messages_has_no_empty_text_blocks():
    messages = _tool_turn_conversation()._build_messages()
    assert len(messages) == 3
    for message in messages:
        assert message["content"], message
        for block in message["content"]:
            if block["type"] == "text":
                assert block["text"].strip(), message


def test_cache_control_still_placed_without_text_blocks():
    messages = CacheController().manage_cache_controls(_tool_turn_conversation()._build_messages())
    assert CacheController().find_cache_control_positions(messages)


# (c) the cache check must recognise Anthropic's "tool_use" block type


def test_shift_moves_cache_control_off_tool_use_only_message():
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "Hi"}]},
        {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "t1", "name": "f", "input": {}, "cache_control": {"type": "ephemeral"}}],
        },
        {"role": "user", "content": [{"type": "text", "text": "next"}]},
    ]
    new_position = CacheController().shift_cache_control_out_of_tool_block(messages, 1)
    assert new_position != 1
    assert "cache_control" not in messages[1]["content"][0]
    assert "cache_control" in messages[new_position]["content"][0]


# (d) only transient errors are retried


@pytest.mark.parametrize(
    "error",
    [
        _status_error(anthropic.BadRequestError, 400),
        _status_error(anthropic.AuthenticationError, 401),
        _status_error(anthropic.NotFoundError, 404),
        ValueError("bug in our code"),
    ],
)
def test_permanent_errors_are_not_retried(monkeypatch, error):
    client = Mock()
    client.messages.create.side_effect = error
    bot = _bot(monkeypatch, client)
    with pytest.raises(type(error)):
        bot.mailbox.send_message(bot)
    assert client.messages.create.call_count == 1


@pytest.mark.parametrize(
    "error",
    [
        _status_error(anthropic.RateLimitError, 429),
        _status_error(anthropic.InternalServerError, 500),
        _status_error(anthropic.APIStatusError, 529),
        anthropic.APIConnectionError(request=httpx.Request("POST", "https://api.anthropic.com")),
    ],
)
def test_transient_errors_are_retried(monkeypatch, error):
    client = Mock()
    ok = SimpleNamespace(content=[], role="assistant")
    client.messages.create.side_effect = [error, ok]
    bot = _bot(monkeypatch, client)
    assert bot.mailbox.send_message(bot) is ok
    assert client.messages.create.call_count == 2


# (e) cached tokens must not be counted in both input and cached


def _usage(input_tokens, output_tokens, creation, read):
    return SimpleNamespace(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_creation_input_tokens=creation,
        cache_read_input_tokens=read,
    )


@pytest.mark.parametrize(
    "creation, read, expected_cached",
    [(50, 200, 250), (None, None, 0)],
)
def test_cached_tokens_recorded_once(monkeypatch, creation, read, expected_cached):
    if not anthropic_bots.METRICS_AVAILABLE:
        pytest.skip("metrics not available")
    recorded = []
    monkeypatch.setattr(
        anthropic_bots.metrics,
        "record_tokens",
        lambda input_tokens, output_tokens, **kw: recorded.append((input_tokens, output_tokens, kw["cached_tokens"])),
    )
    client = Mock()
    client.messages.create.return_value = SimpleNamespace(content=[], role="assistant", usage=_usage(100, 10, creation, read))
    bot = _bot(monkeypatch, client)
    bot.mailbox.send_message(bot)
    assert recorded == [(100, 10, expected_cached)]
