"""Loading a bot must not tag imported, process-wide functions with its module context.

Regression: a tool module that imports bots.tools.code_tools.view, saved and loaded,
used to set view.__module_context__ on the real function. A later bot that added view
trusted that stale tag, never recorded the module, and lost view on save/load. It only
showed up when such a test ran earlier in the same process.
"""

import importlib
import sys
import textwrap

import bots.tools.code_tools as code_tools
from bots.foundation.anthropic_bots import AnthropicBot
from bots.foundation.base import Engines


def _bot():
    return AnthropicBot(name="T", model_engine=Engines.CLAUDE46_SONNET, max_tokens=100, api_key="x", autosave=False)


def _roundtrip(bot, path):
    bot.save(str(path))
    return AnthropicBot.load(str(path), api_key="x")


def test_loading_does_not_tag_imported_functions(tmp_path, monkeypatch):
    (tmp_path / "peek_tool_mod.py").write_text(textwrap.dedent('''
            from bots.tools.code_tools import view


            def peek(file_path: str) -> str:
                """Show a file. Use when you need to peek."""
                return view(file_path)
            '''))
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delattr(code_tools.view, "__module_context__", raising=False)
    mod = importlib.import_module("peek_tool_mod")
    try:
        bot = _bot()
        bot.add_tools(mod.peek)
        loaded = _roundtrip(bot, tmp_path / "a.bot")
        assert "peek" in loaded.tool_handler.function_map
        assert not hasattr(code_tools.view, "__module_context__")

        bot2 = _bot()
        bot2.add_tools(code_tools.view)
        loaded2 = _roundtrip(bot2, tmp_path / "b.bot")
        assert "view" in loaded2.tool_handler.function_map
    finally:
        sys.modules.pop("peek_tool_mod", None)


def test_add_tool_records_a_context_made_elsewhere(tmp_path, monkeypatch):
    """A function already carrying a context from another handler still saves and loads."""
    other = _bot()
    other.add_tools(code_tools.view)
    tagged = other.tool_handler.function_map["view"]
    assert hasattr(tagged, "__module_context__")

    bot = _bot()
    bot.add_tools(tagged)
    assert tagged.__module_context__.file_path in bot.tool_handler.modules
    loaded = _roundtrip(bot, tmp_path / "c.bot")
    assert "view" in loaded.tool_handler.function_map
