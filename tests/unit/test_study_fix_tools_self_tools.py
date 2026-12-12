"""Regression tests for self_tools fixes found in the repo study.

1. branch_self grafted earlier branches again (each deep copy already held them),
   so N prompts produced N(N+1)/2 children instead of N.
2. Branch nodes were left under a tool_use node without a tool_result, and
   subagent copied the bot at a tool_use node without one either (and grafted
   nothing back, because it read replies from the subagent's final leaf).

These use a small stub bot: no network, no API keys.
"""

from bots.foundation.base import ConversationNode
from bots.tools.self_tools import branch_self, subagent


class _StubToolHandler:
    def __init__(self):
        self.requests = []
        self.results = []

    def clear(self):
        self.requests = []
        self.results = []

    def generate_response_schema(self, request, tool_output_kwargs):
        return {"type": "tool_result", "tool_use_id": request["id"], "content": tool_output_kwargs}


class _StubBot:
    """Minimal bot: respond() adds a user node and an assistant reply."""

    def __init__(self):
        self.conversation = ConversationNode(role="empty", content="")
        self.autosave = False
        self.tool_handler = _StubToolHandler()

    def respond(self, prompt):
        self.conversation = self.conversation._add_reply(role="user", content=prompt)
        text = f"reply to: {prompt}"
        self.conversation = self.conversation._add_reply(role="assistant", content=text)
        return text


def _bot_at_tool_use(tool_name):
    """A stub bot whose cursor is on an assistant node that called `tool_name`."""
    bot = _StubBot()
    user = bot.conversation._add_reply(role="user", content="please branch")
    assistant = user._add_reply(role="assistant", content="branching")
    assistant.tool_calls = [{"id": "toolu_1", "name": tool_name, "input": {}}]
    bot.conversation = assistant
    return bot, assistant


def _first_user_nodes(node):
    return [r for r in node.replies if r.role == "user"]


def test_branch_self_sequential_grafts_each_branch_once():
    bot, assistant = _bot_at_tool_use("branch_self")
    result = branch_self(self_prompts="['a', 'b', 'c']", parallel="False", recombine="none", _bot=bot)
    assert "Successfully completed 3/3" in result
    prompts = [n.content for n in assistant.replies]
    assert sorted(prompts) == ["a", "b", "c"], prompts


def test_branch_self_parallel_grafts_each_branch_once():
    bot, assistant = _bot_at_tool_use("branch_self")
    result = branch_self(self_prompts="['a', 'b', 'c', 'd']", parallel="True", recombine="none", _bot=bot)
    assert "Successfully completed 4/4" in result
    prompts = [n.content for n in assistant.replies]
    assert sorted(prompts) == ["a", "b", "c", "d"], prompts


def test_branch_self_without_tool_context_keeps_existing_replies_once():
    bot = _StubBot()
    root = bot.conversation
    root._add_reply(role="user", content="existing sibling")
    result = branch_self(self_prompts="['a', 'b']", parallel="False", recombine="none", _bot=bot)
    assert "Successfully completed 2/2" in result
    prompts = sorted(n.content for n in root.replies)
    assert prompts == ["a", "b", "existing sibling"], prompts


def test_branch_nodes_carry_tool_result_for_the_tool_use():
    bot, assistant = _bot_at_tool_use("branch_self")
    branch_self(self_prompts="['a', 'b']", parallel="False", recombine="none", _bot=bot)
    branches = _first_user_nodes(assistant)
    assert len(branches) == 2
    for node in branches:
        ids = [r.get("tool_use_id") for r in node.tool_results]
        assert ids == ["toolu_1"], (node.content, node.tool_results)
    # The main thread is untouched: the cursor is back on the tool_use node
    assert bot.conversation is assistant


def test_subagent_grafts_its_work_back_with_tool_result():
    bot, assistant = _bot_at_tool_use("subagent")
    result = subagent(tasks="['task one']", _bot=bot)
    assert result.startswith("Completed 1 tasks"), result
    branches = _first_user_nodes(assistant)
    assert len(branches) == 1, [n.content for n in assistant.replies]
    node = branches[0]
    assert node.content.endswith("task one")
    assert [r.get("tool_use_id") for r in node.tool_results] == ["toolu_1"]
    assert node.parent is assistant
    assert bot.conversation is assistant
