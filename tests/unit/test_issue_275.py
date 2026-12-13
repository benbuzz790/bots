"""Issue #275: AnthropicBot can set thinking and effort.

``thinking`` is sent unchanged and ``effort`` as ``output_config={"effort": ...}``, each
only when set. Both are saved with the bot. Thinking blocks in a reply are sent back in
the assistant message on the next request.
"""

import os
import re
from types import SimpleNamespace
from unittest.mock import Mock

import anthropic
import pytest

import bots.foundation.anthropic_bots as anthropic_bots
from bots.flows.functional_prompts import par_branch
from bots.foundation.anthropic_bots import AnthropicBot, AnthropicNode, _add_thinking_and_effort
from bots.foundation.base import Bot, Engines

ADAPTIVE = {"type": "adaptive"}
THINKING_BLOCK = {"type": "thinking", "thinking": "", "signature": "sig-abc"}


def _text_response(text="Answer"):
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], role="assistant")


@pytest.fixture
def client(monkeypatch):
    """A fake Anthropic client; every request returns a plain text reply."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    fake = Mock()
    fake.messages.create.side_effect = lambda **kwargs: _text_response()
    monkeypatch.setattr(anthropic, "Anthropic", Mock(return_value=fake))
    return fake


def _make_bot(**kwargs):
    return AnthropicBot(api_key="test-key", model_engine=Engines.CLAUDE55_SONNET, autosave=False, **kwargs)


def _request(bot, client):
    bot.respond("Hello")
    return client.messages.create.call_args.kwargs


def test_default_request_has_no_thinking_or_output_config(client):
    bot = _make_bot()
    assert bot.thinking is None and bot.effort is None

    kwargs = _request(bot, client)
    assert "thinking" not in kwargs
    assert "output_config" not in kwargs


@pytest.mark.parametrize("thinking", [ADAPTIVE, {"type": "disabled"}])
def test_thinking_is_sent_unchanged(client, thinking):
    kwargs = _request(_make_bot(thinking=thinking), client)
    assert kwargs["thinking"] == thinking
    assert "output_config" not in kwargs


@pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh", "max"])
def test_effort_is_sent_in_output_config(client, effort):
    kwargs = _request(_make_bot(effort=effort), client)
    assert kwargs["output_config"] == {"effort": effort}
    assert "thinking" not in kwargs


def test_both_settings_are_sent(client):
    kwargs = _request(_make_bot(thinking=ADAPTIVE, effort="low"), client)
    assert kwargs["thinking"] == ADAPTIVE
    assert kwargs["output_config"] == {"effort": "low"}


def test_effort_merges_into_existing_output_config():
    fmt = {"type": "json_schema", "schema": {"type": "object"}}
    create_dict = {"model": "m", "output_config": {"format": fmt}}
    _add_thinking_and_effort(create_dict, None, "low")
    assert create_dict["output_config"] == {"format": fmt, "effort": "low"}


def test_unset_settings_leave_request_unchanged():
    create_dict = {"model": "m", "output_config": {"format": {"type": "json_schema"}}}
    _add_thinking_and_effort(create_dict, None, None)
    assert create_dict == {"model": "m", "output_config": {"format": {"type": "json_schema"}}}


def test_settings_survive_save_and_load(client, tmp_path):
    bot = _make_bot(thinking=ADAPTIVE, effort="low")
    path = bot.save(str(tmp_path / "issue275.bot"))

    loaded = Bot.load(path, api_key="test-key")
    assert isinstance(loaded, AnthropicBot)
    assert loaded.thinking == ADAPTIVE
    assert loaded.effort == "low"

    loaded.autosave = False
    kwargs = _request(loaded, client)
    assert kwargs["thinking"] == ADAPTIVE
    assert kwargs["output_config"] == {"effort": "low"}


def test_defaults_survive_save_and_load(client, tmp_path):
    path = _make_bot().save(str(tmp_path / "issue275_default.bot"))
    loaded = Bot.load(path, api_key="test-key")
    assert loaded.thinking is None and loaded.effort is None


def test_settings_survive_bot_copy():
    bot = _make_bot(thinking=ADAPTIVE, effort="high")
    (copy,) = bot * 1
    assert copy is not bot
    assert copy.thinking == ADAPTIVE
    assert copy.effort == "high"


def test_settings_reach_every_par_branch_request(client):
    bot = _make_bot(thinking=ADAPTIVE, effort="medium")
    responses, nodes = par_branch(bot, ["one", "two", "three"])

    assert responses == ["Answer"] * 3
    calls = client.messages.create.call_args_list
    assert len(calls) == 3
    for call in calls:
        assert call.kwargs["thinking"] == ADAPTIVE
        assert call.kwargs["output_config"] == {"effort": "medium"}


# --- Thinking blocks go back to the API ---------------------------------------------


def _tool_use_response():
    """A reply with a thinking block, no text, and one tool call."""
    return SimpleNamespace(
        role="assistant",
        content=[
            SimpleNamespace(**THINKING_BLOCK),
            SimpleNamespace(type="tool_use", id="toolu_1", name="add_one", input={"x": "1"}),
        ],
    )


def add_one(x: str) -> str:
    """Add one to x."""
    return str(int(x) + 1)


def test_thinking_blocks_are_sent_back_with_tool_use(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    fake = Mock()
    replies = iter([_tool_use_response(), _text_response("2")])
    fake.messages.create.side_effect = lambda **kwargs: next(replies)
    monkeypatch.setattr(anthropic, "Anthropic", Mock(return_value=fake))

    bot = _make_bot(thinking=ADAPTIVE)
    bot.add_tools(add_one)
    bot.respond("What is 1 + 1?")  # thinking + tool call; the tool runs
    bot.respond("Go on.")  # sends the tool result back

    second = fake.messages.create.call_args_list[1].kwargs["messages"]
    assistant = [m for m in second if m["role"] == "assistant"][-1]
    # Thinking first, unchanged and without cache_control; no invented "~" text block.
    assert assistant["content"][0] == THINKING_BLOCK
    assert [b["type"] for b in assistant["content"]] == ["thinking", "tool_use"]
    assert second[-1]["role"] == "user"
    assert second[-1]["content"][0]["type"] == "tool_result"


def test_thinking_blocks_survive_save_and_load(monkeypatch, tmp_path):
    root = AnthropicNode._create_empty(AnthropicNode)
    user = root._add_reply(role="user", content="Hi")
    reply = user._add_reply(role="assistant", content="Hello", thinking_blocks=[THINKING_BLOCK])

    data = reply._root_dict()
    restored = AnthropicNode._from_dict(data)
    leaf = restored.replies[0].replies[0]
    messages = leaf._build_messages()
    assert messages[-1]["content"] == [THINKING_BLOCK, {"type": "text", "text": "Hello"}]


def test_cache_control_is_never_put_on_a_thinking_block():
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "Hi"}]},
        {"role": "assistant", "content": [dict(THINKING_BLOCK), {"type": "tool_use", "id": "t", "name": "n", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "ok"}]},
        {"role": "assistant", "content": [dict(THINKING_BLOCK)]},
    ]
    cc = anthropic_bots.CacheController()
    for position in range(len(messages)):
        cc.insert_cache_control(messages, position)
    for message in messages:
        for block in message["content"]:
            if block["type"] == "thinking":
                assert "cache_control" not in block


def test_node_without_thinking_blocks_builds_as_before():
    root = AnthropicNode._create_empty(AnthropicNode)
    user = root._add_reply(role="user", content="Hi")
    reply = user._add_reply(role="assistant", content="Hello")
    assert reply._build_messages()[-1]["content"] == [{"type": "text", "text": "Hello"}]


# --- Temperature with thinking ---------------------------------------------------------


@pytest.fixture
def sdk_with_temperature(monkeypatch):
    """Pretend the installed SDK still accepts ``temperature`` (SDKs before 2.x)."""
    monkeypatch.setattr(anthropic_bots, "_SDK_ACCEPTS_TEMPERATURE", True)


def _temperature_bot(**kwargs):
    return AnthropicBot(api_key="test-key", model_engine=Engines.CLAUDE46_SONNET, autosave=False, **kwargs)


@pytest.mark.parametrize("thinking", [ADAPTIVE, {"type": "enabled", "budget_tokens": 1024}])
def test_enabled_thinking_leaves_out_temperature(client, sdk_with_temperature, thinking):
    kwargs = _request(_temperature_bot(thinking=thinking), client)
    assert kwargs["thinking"] == thinking
    assert "temperature" not in kwargs


@pytest.mark.parametrize("thinking", [None, {"type": "disabled"}])
def test_temperature_kept_when_thinking_off(client, sdk_with_temperature, thinking):
    bot = _temperature_bot(thinking=thinking)
    kwargs = _request(bot, client)
    assert kwargs["temperature"] == bot.temperature


# --- SDK floor ------------------------------------------------------------------------

# 0.77.0 is the first anthropic release whose Messages.create takes ``output_config``,
# where ``effort`` is sent; older SDKs raise TypeError on it.
OUTPUT_CONFIG_SDK = (0, 77, 0)
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.mark.parametrize("path", ["setup.py", "requirements.txt", os.path.join("bots", "requirements.txt")])
def test_declared_sdk_floor_accepts_output_config(path):
    with open(os.path.join(REPO_ROOT, path), encoding="utf-8") as f:
        match = re.search(r"anthropic>=([\d.]+)", f.read())
    assert match, f"no anthropic floor in {path}"
    assert tuple(int(part) for part in match.group(1).split(".")) >= OUTPUT_CONFIG_SDK


# --- Live API -----------------------------------------------------------------------


@pytest.mark.api
def test_live_low_effort_reply_is_valid():
    if not os.getenv("ANTHROPIC_API_KEY"):
        pytest.skip("ANTHROPIC_API_KEY not set")
    bot = AnthropicBot(effort="low", max_tokens=1024, autosave=False)
    reply = bot.respond("Reply with the single word: pong")
    assert isinstance(reply, str) and reply.strip()
    assert "pong" in reply.lower()
