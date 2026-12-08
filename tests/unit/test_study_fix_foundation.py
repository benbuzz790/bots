"""Regression tests for foundation bugs found in the Dec 2026 repo study (base.py, models.py).

Provider-specific fixes have their own files: test_study_fix_foundation_{anthropic,openai,gemini}.py
"""

import copy
from typing import Any, Optional

from bots.foundation.base import Bot, ConversationNode
from bots.foundation.models import Model
from bots.testing.mock_bot import MockBot, MockMailbox, MockToolHandler


class _MinimalBot(Bot):
    """Bot subclass that relies on Bot.__init__'s own default for `conversation`."""

    @staticmethod
    def _resolve_model_engine(model_engine: Any, api_key: Optional[str]) -> Model:
        return Model.GPT4O

    def __init__(self):
        super().__init__(
            api_key=None,
            model_engine=Model.GPT4O,
            max_tokens=100,
            temperature=0.0,
            name="minimal",
            role="assistant",
            role_description="test",
            tool_handler=MockToolHandler(),
            mailbox=MockMailbox(),
            autosave=False,
        )


def test_bot_default_conversation_is_not_shared_between_instances():
    """Bot.__init__'s default conversation must be a fresh node per bot, not one shared object."""
    a = _MinimalBot()
    b = _MinimalBot()
    assert a.conversation is not b.conversation
    a.conversation._add_reply(content="only in a", role="user")
    assert b.conversation.replies == []


def test_deepcopy_points_tool_handler_at_the_copy():
    """A copied bot's tool handler must reference the copy, so tools receive `_bot`."""
    bot = MockBot()
    bot.tool_handler.bot = bot  # what every real provider bot does in __init__
    clone = copy.deepcopy(bot)
    assert clone.tool_handler is not bot.tool_handler
    assert clone.tool_handler.bot is clone


def test_deepcopy_sets_tool_handler_bot_even_when_original_had_none():
    bot = MockBot()
    clone = copy.deepcopy(bot)
    assert getattr(clone.tool_handler, "bot", None) is clone


def test_gpt41_spec_has_current_pricing_and_output_limit():
    spec = Model.GPT41.spec
    assert spec.cost_input == 2.00
    assert spec.cost_output == 8.00
    assert spec.max_tokens == 32_768


def test_conversation_node_import_still_available():
    """Keep the public ConversationNode._create_empty helper working (used by the old default)."""
    node = ConversationNode._create_empty()
    assert node._is_empty()
