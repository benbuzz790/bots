"""Bots package initialization and primary interface.
This module serves as the main entry point for the bots package, providing
access to:
- Core bot implementations:
    - AnthropicBot: Claude-based bot implementation
    - ChatGPT_Bot: GPT-based bot implementation
    - GeminiBot: Gemini-based bot implementation
- Development tools:
    - toolify: Convert functions to bot tools
- Tool collections:
    - python_editing_tools: Python code modification utilities
    - meta_tools: Bot self-modification capabilities
    - terminal_tools: Command-line interaction tools
    - code_tools: General code manipulation utilities
    - self_tools: Bot introspection utilities
The package follows a layered architecture with foundation, flows, and tools
layers. All commonly used components are imported here for convenient access.

Note:
    For experimental LLM-powered code generation decorators (@lazy, @lazy_fn, @lazy_class),
    see: https://github.com/benbuzz790/lazy-impl
    Install with: pip install git+https://github.com/benbuzz790/lazy-impl.git

Example Usage:
    >>> from bots import AnthropicBot
    >>> import bots.tools.code_tools as code_tools
    >>>
    >>> # Initialize and equip bot
    >>> bot = AnthropicBot()
    >>> bot.add_tools(code_tools)
    >>>
    >>> # Single response
    >>> response = bot.respond("Please write a basic Flask app")
    >>>
    >>> # Interactive mode
    >>> bot.chat()
"""

# Development and project management tools
from .dev.decorators import toolify

# Core bot implementations and base classes
from .foundation.anthropic_bots import AnthropicBot
from .foundation.base import load
from .foundation.gemini_bots import GeminiBot
from .foundation.models import Engines, Model, ModelResolutionError
from .foundation.openai_bots import ChatGPT_Bot

# Tool collections for bot capabilities
from .tools import (
    code_tools,
    meta_tools,
    python_editing_tools,
    python_execution_tool,
    self_tools,
    terminal_tools,
)

__all__ = [
    # Core bot implementations
    "AnthropicBot",
    "ChatGPT_Bot",
    "GeminiBot",
    "Engines",
    "Model",
    "ModelResolutionError",
    "load",
    # Development tools
    "toolify",
    # Tool collections
    "python_editing_tools",
    "python_execution_tool",
    "meta_tools",
    "terminal_tools",
    "self_tools",
    "code_tools",
]
