"""AnthropicBot's cache policy: "auto" places cache breakpoints, "off" sends none.

The policy is a plain string on the bot, so it survives save, load and copies; the mailbox
maps it to a CacheController subclass through CACHE_CONTROLLERS.
"""

from types import SimpleNamespace
from unittest.mock import Mock

import anthropic
import pytest

from bots.flows.functional_prompts import par_branch
from bots.foundation.anthropic_bots import (
    CACHE_CONTROLLERS,
    AnthropicBot,
    CacheController,
    NoCacheController,
    cache_controller_for,
)
from bots.foundation.base import Bot, Engines


def _text_response(text="Answer"):
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], role="assistant")


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    fake = Mock()
    fake.messages.create.side_effect = lambda **kwargs: _text_response()
    monkeypatch.setattr(anthropic, "Anthropic", Mock(return_value=fake))
    return fake


def _make_bot(**kwargs):
    return AnthropicBot(api_key="test-key", model_engine=Engines.CLAUDE55_SONNET, autosave=False, **kwargs)


def _has_cache_control(obj) -> bool:
    if isinstance(obj, dict):
        return "cache_control" in obj or any(_has_cache_control(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_has_cache_control(v) for v in obj)
    return False


def _add_tool(bot):
    def lookup(name: str) -> str:
        """Look up a name.

        Args:
            name: The name to look up
        """
        return name

    bot.add_tools(lookup)


def test_default_policy_is_auto_and_marks_the_request(client):
    bot = _make_bot()
    _add_tool(bot)
    assert bot.cache == "auto"
    bot.respond("Hello")
    kwargs = client.messages.create.call_args.kwargs
    assert _has_cache_control(kwargs["messages"])
    assert kwargs["tools"][-1].get("cache_control") == {"type": "ephemeral"}


def test_off_policy_sends_no_cache_control(client):
    bot = _make_bot(cache="off")
    _add_tool(bot)
    bot.respond("Hello")
    bot.respond("Again")  # a second turn, where "auto" would add a breakpoint
    for call in client.messages.create.call_args_list:
        assert not _has_cache_control(call.kwargs["messages"])
        assert not _has_cache_control(call.kwargs.get("tools") or [])


def test_off_policy_reaches_every_par_branch_request(client):
    bot = _make_bot(cache="off")
    bot.respond("Shared prefix")
    par_branch(bot, ["one", "two"])
    for call in client.messages.create.call_args_list:
        assert not _has_cache_control(call.kwargs["messages"])


def test_unknown_policy_is_rejected():
    with pytest.raises(ValueError, match="cache must be one of"):
        _make_bot(cache="sometimes")


def test_policy_survives_save_load_and_copy(client, tmp_path):
    bot = _make_bot(cache="off")
    loaded = Bot.load(bot.save(str(tmp_path / "nocache.bot")), api_key="test-key")
    assert loaded.cache == "off"
    (copy,) = bot * 1
    assert copy.cache == "off"


def test_registry_and_fallback_for_bots_saved_before_the_policy():
    assert CACHE_CONTROLLERS == {"auto": CacheController, "off": NoCacheController}
    assert issubclass(NoCacheController, CacheController)
    assert type(cache_controller_for(SimpleNamespace())) is CacheController
    assert type(cache_controller_for(SimpleNamespace(cache="off"))) is NoCacheController


def test_no_cache_controller_strips_existing_breakpoints():
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "a", "cache_control": {"type": "ephemeral"}}]},
        {"role": "assistant", "content": {"type": "text", "text": "b", "cache_control": {"type": "ephemeral"}}},
        {"role": "user", "content": "plain"},
    ]
    assert not _has_cache_control(NoCacheController().manage_cache_controls(messages))


def test_no_cache_controller_strips_tool_result_content_but_not_tool_input():
    marker = {"type": "ephemeral"}
    tool_use = {"type": "tool_use", "id": "t1", "name": "f", "input": {"cache_control": "user data"}}
    result_block = {"type": "text", "text": "out", "cache_control": dict(marker)}
    plain_block = {"type": "text", "text": "plain"}
    messages = [
        {"role": "assistant", "content": [tool_use]},
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "t1", "content": [result_block, plain_block]}],
        },
        {
            "role": "user",
            "content": {
                "type": "tool_result",
                "tool_use_id": "t2",
                "content": [{"type": "text", "text": "x", "cache_control": dict(marker)}],
            },
        },
    ]
    out = NoCacheController().manage_cache_controls(messages)
    assert "cache_control" not in out[1]["content"][0]["content"][0]
    assert out[1]["content"][0]["content"][1] == {"type": "text", "text": "plain"}
    assert "cache_control" not in out[2]["content"]["content"][0]
    assert out[0]["content"][0]["input"] == {"cache_control": "user data"}
