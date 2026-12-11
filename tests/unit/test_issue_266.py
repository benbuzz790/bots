"""Issue #266: subagent must start a fresh agent, not a copy of the caller's conversation.

The subagent gets the caller's class, model, settings, tools and API key, but an
empty conversation. It sees only the task text, and only its result comes back.
No network: respond() is stubbed on the AnthropicBot class.
"""

from bots.foundation.anthropic_bots import AnthropicBot
from bots.tools.self_tools import subagent


def _parent_bot():
    bot = AnthropicBot(api_key="dummy-key", model_engine="claude-sonnet-4-6", max_tokens=1234, temperature=0.3, autosave=False)
    bot.add_tools(subagent)
    user = bot.conversation._add_reply(role="user", content="SECRET parent context")
    assistant = user._add_reply(role="assistant", content="calling subagent")
    assistant.tool_calls = [{"type": "tool_use", "id": "toolu_1", "name": "subagent", "input": {}}]
    bot.conversation = assistant
    return bot, assistant


def _stub_respond(seen):
    def respond(self, prompt, role="user"):
        seen.append((self, prompt, [n.content for n in _path(self.conversation)]))
        self.conversation = self.conversation._add_reply(role="user", content=prompt)
        self.conversation = self.conversation._add_reply(role="assistant", content=f"done: {prompt}")
        return f"done: {prompt}"

    return respond


def _path(node):
    nodes = []
    while node is not None:
        nodes.append(node)
        node = node.parent
    return list(reversed(nodes))


def test_subagent_starts_with_empty_conversation(monkeypatch):
    bot, assistant = _parent_bot()
    seen = []
    monkeypatch.setattr(AnthropicBot, "respond", _stub_respond(seen))

    result = subagent(tasks="['write the report']", _bot=bot)

    assert "done: Task 1/1: write the report" in result
    sub, prompt, history = seen[0]
    assert sub is not bot
    assert "SECRET parent context" not in history
    assert "calling subagent" not in history
    assert sub.conversation.parent.parent.parent is None  # root -> user -> assistant
    assert not sub.conversation._find_root().pending_results


def test_subagent_keeps_class_settings_tools_and_key(monkeypatch):
    bot, _ = _parent_bot()
    seen = []
    monkeypatch.setattr(AnthropicBot, "respond", _stub_respond(seen))

    subagent(tasks="['t']", _bot=bot)

    sub = seen[0][0]
    assert type(sub) is AnthropicBot
    assert sub.model_engine == bot.model_engine
    assert sub.max_tokens == 1234 and sub.temperature == 0.3
    assert sub.api_key == "dummy-key"
    assert "subagent" in {t["name"] for t in sub.tool_handler.tools}
    assert sub.autosave is False


def test_subagent_leaves_caller_conversation_untouched(monkeypatch):
    bot, assistant = _parent_bot()
    monkeypatch.setattr(AnthropicBot, "respond", _stub_respond([]))

    subagent(tasks="['a', 'b']", _bot=bot)

    assert bot.conversation is assistant
    assert assistant.replies == []
    assert assistant.pending_results == []
