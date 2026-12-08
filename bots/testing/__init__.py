"""Testing utilities for the bots framework.

This module provides mock implementations and testing utilities for bot development:

- MockBot: A mock bot implementation for testing
- MockToolHandler: Mock tool handler for testing tool interactions
- MockMailbox: Mock mailbox for testing message passing
- MockConversationNode: Mock conversation node for testing conversation flows
- create_test_conversation: Helper to create test conversation structures
- create_mock_bot_with_tools: Helper to create mock bots with tools
- assert_conversation_flow: Assert conversation flow correctness
- assert_tool_called: Assert that a tool was called
- assert_tool_called_with: Assert that a tool was called with specific arguments

Example:
    >>> from bots.testing import MockBot, assert_tool_called
    >>> bot = MockBot()
    >>> # Use bot in tests
"""

from .mock_bot import (
    MockBot,
    MockConversationNode,
    MockMailbox,
    MockToolHandler,
    assert_conversation_flow,
    assert_tool_called,
    assert_tool_called_with,
    create_mock_bot_with_tools,
    create_test_conversation,
)

__all__ = [
    "MockBot",
    "MockToolHandler",
    "MockMailbox",
    "MockConversationNode",
    "create_test_conversation",
    "create_mock_bot_with_tools",
    "assert_conversation_flow",
    "assert_tool_called",
    "assert_tool_called_with",
]
