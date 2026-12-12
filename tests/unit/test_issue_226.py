"""Issue #226: "Backup failed: maximum recursion depth exceeded" in long conversations.

The CLI backs up the bot with ``bot * 1`` (a deepcopy) before every message. Deepcopying
the conversation tree recursed once per node (several stack frames each), so a long
conversation hit the recursion limit. The failed copy also left the bot with
``callbacks = None``, which is why the output callbacks died while the CLI kept running.
"""

import copy
import sys
from unittest.mock import MagicMock

from bots.dev.cli import CLIContext
from bots.foundation.anthropic_bots import AnthropicBot
from bots.foundation.base import ConversationNode, Engines

# Deeper than the recursion limit, so any per-node recursion fails.
DEPTH = sys.getrecursionlimit() + 200


def _long_bot():
    bot = AnthropicBot(model_engine=Engines.CLAUDE46_SONNET)
    node = bot.conversation
    for i in range(DEPTH):
        node = node._add_reply(role="user" if i % 2 == 0 else "assistant", content=f"message {i}")
    bot.conversation = node
    return bot


def test_deepcopy_of_deep_conversation_tree():
    root = ConversationNode._create_empty()
    node = root
    for i in range(DEPTH):
        node = node._add_reply(role="user", content=f"m{i}")
    branch = root.replies[0]._add_reply(role="assistant", content="side branch")

    copied = copy.deepcopy(node)

    assert copied is not node
    assert copied.content == node.content
    assert len(copied._path_from_root()) == DEPTH
    new_root = copied._find_root()
    assert new_root is not root
    # The whole tree is copied, including the side branch, with parents linked up.
    side = new_root.replies[0].replies[1]
    assert side.content == "side branch" and side is not branch
    assert side.parent is new_root.replies[0]
    # The copy is independent of the original.
    copied.content = "changed"
    assert node.content == f"m{DEPTH - 1}"


def test_bot_copy_of_long_conversation():
    bot = _long_bot()
    callbacks = MagicMock()
    bot.callbacks = callbacks

    [copy_bot] = bot * 1

    assert copy_bot.conversation is not bot.conversation
    assert copy_bot.conversation.content == bot.conversation.content
    assert len(copy_bot.conversation._path_from_root()) == DEPTH
    assert bot.callbacks is callbacks
    assert copy_bot.callbacks is callbacks


def test_cli_backup_of_long_conversation():
    context = CLIContext()
    context.config.verbose = True
    bot = _long_bot()
    callbacks = MagicMock()
    bot.callbacks = callbacks
    context.bot_instance = bot

    assert context.create_backup("before_user_message") is True
    assert context.bot_backup is not None
    assert bot.callbacks is callbacks


def test_failed_copy_keeps_callbacks(monkeypatch):
    """If copying fails anyway, the original bot must keep its callbacks."""
    bot = AnthropicBot(model_engine=Engines.CLAUDE46_SONNET)
    callbacks = MagicMock()
    bot.callbacks = callbacks

    def boom(*args, **kwargs):
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(copy, "deepcopy", boom)
    try:
        bot * 1
    except RecursionError:
        pass
    assert bot.callbacks is callbacks


def test_bot_copy_with_detached_cursor():
    """remove_context can drop the cursor's branch from its parent's replies.

    The cursor keeps its parent chain but can't be reached from the root, so the copy
    must collect nodes from the cursor too, or the backup shares the live conversation.
    """
    bot = AnthropicBot(model_engine=Engines.CLAUDE46_SONNET)
    u1 = bot.conversation._add_reply(role="user", content="u1")
    a1 = u1._add_reply(role="assistant", content="a1")
    u2 = a1._add_reply(role="user", content="u2")
    cursor = u2._add_reply(role="assistant", content="a2")
    u1.replies.remove(a1)  # detach the branch, as remove_context can
    bot.conversation = cursor

    [copy_bot] = bot * 1

    copied = copy_bot.conversation
    assert copied is not cursor
    assert copied.content == "a2"
    assert copied.parent is not u2 and copied.parent.content == "u2"
    assert copied.parent.replies == [copied]
    assert copied._find_root() is not bot.conversation._find_root()
    assert copied._find_root().replies[0].content == "u1"
    copied.content = "changed"
    assert cursor.content == "a2"
