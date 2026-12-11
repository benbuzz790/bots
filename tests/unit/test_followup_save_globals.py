"""Follow-up fix to saving module globals: one rule for every type.

A global that JSON can't write is stored with dill. If dill can't store it either,
save() raises ValueError when a function of the module reads it, and leaves it out
otherwise. Before, this applied only to lists and dicts; other types (tuples, sets,
None, class instances) were dropped silently even when a tool read them.

The globals below are set on the module after import, so re-running the module
source on load does not bring them back: only the saved value can.
"""

import sys
import textwrap

import pytest

from bots.foundation.anthropic_bots import AnthropicBot


def _file_module(tmp_path, monkeypatch, name, body):
    path = tmp_path / f"{name}.py"
    path.write_text(textwrap.dedent(body))
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, name, raising=False)
    module = __import__(name)
    monkeypatch.setitem(sys.modules, name, module)
    return module


def _bot_with(tool):
    bot = AnthropicBot(api_key="test-key", autosave=False, enable_tracing=False)
    bot.add_tools(tool)
    return bot


READER = '''
    def read() -> str:
        """Read the module-level setting."""
        return repr(SETTING)
    '''


class Point:
    """A plain class instance dill can store."""

    def __init__(self, x, y):
        self.x, self.y = x, y

    def __repr__(self):
        return f"Point({self.x}, {self.y})"


@pytest.mark.parametrize(
    "value, expected",
    [
        ((1, 2, 3), "(1, 2, 3)"),
        (frozenset({"a"}), "frozenset({'a'})"),
        ({7}, "{7}"),
        (None, "None"),
        (b"raw", "b'raw'"),
        (2 + 3j, "(2+3j)"),
        (Point(1, 2), "Point(1, 2)"),
    ],
    ids=["tuple", "frozenset", "set", "none", "bytes", "complex", "instance"],
)
def test_non_json_global_a_tool_reads_survives_save_and_load(tmp_path, monkeypatch, value, expected):
    module = _file_module(tmp_path, monkeypatch, "followup_setting_tool", READER)
    module.SETTING = value  # not in the source: only the save can restore it
    bot = _bot_with(module.read)
    assert bot.tool_handler.function_map["read"]() == expected

    saved = bot.save(str(tmp_path / "setting.bot"))
    monkeypatch.delitem(sys.modules, "followup_setting_tool", raising=False)
    loaded = AnthropicBot.load(saved, api_key="test-key")

    assert loaded.tool_handler.function_map["read"]() == expected


def test_save_refuses_an_unstorable_global_a_tool_reads(tmp_path, monkeypatch):
    module = _file_module(tmp_path, monkeypatch, "followup_gen_tool", READER)
    module.SETTING = (i for i in range(3))  # a generator: neither JSON nor dill can store it
    bot = _bot_with(module.read)
    target = tmp_path / "gen.bot"

    with pytest.raises(ValueError, match="SETTING") as excinfo:
        bot.save(str(target))

    assert "a tool reads it" in str(excinfo.value)


def test_save_refuses_an_unstorable_instance_a_tool_reads(tmp_path, monkeypatch):
    class Holder:
        def __init__(self):
            self.stream = (i for i in range(3))

    module = _file_module(tmp_path, monkeypatch, "followup_holder_tool", READER)
    module.SETTING = Holder()
    bot = _bot_with(module.read)

    with pytest.raises(ValueError, match="SETTING"):
        bot.save(str(tmp_path / "holder.bot"))


def test_unstorable_global_no_tool_reads_is_left_out(tmp_path, monkeypatch):
    module = _file_module(
        tmp_path,
        monkeypatch,
        "followup_unread_tool",
        '''
        def hello() -> str:
            """Say hello."""
            return "hello"
        ''',
    )
    module.SCRATCH = (i for i in range(3))  # nothing reads it
    bot = _bot_with(module.hello)

    saved = bot.save(str(tmp_path / "unread.bot"))
    monkeypatch.delitem(sys.modules, "followup_unread_tool", raising=False)
    loaded = AnthropicBot.load(saved, api_key="test-key")

    assert loaded.tool_handler.function_map["hello"]() == "hello"


def test_imported_modules_and_functions_still_restore(tmp_path, monkeypatch):
    module = _file_module(
        tmp_path,
        monkeypatch,
        "followup_imports_tool",
        '''
        import json
        from textwrap import dedent

        LIMIT = 3
        NAMES = ("a", "b")


        def show() -> str:
            """Use an imported module, an imported function and two globals."""
            return json.dumps([dedent("  x"), LIMIT, list(NAMES)])
        ''',
    )
    bot = _bot_with(module.show)

    saved = bot.save(str(tmp_path / "imports.bot"))
    monkeypatch.delitem(sys.modules, "followup_imports_tool", raising=False)
    loaded = AnthropicBot.load(saved, api_key="test-key")

    assert loaded.tool_handler.function_map["show"]() == '["x", 3, ["a", "b"]]'


def test_copying_a_bot_does_not_raise_for_an_unstorable_global(tmp_path, monkeypatch):
    # In-memory copies never go through JSON or dill for globals, so the rule is for saves only.
    module = _file_module(tmp_path, monkeypatch, "followup_copy_tool", READER)
    module.SETTING = (i for i in range(3))
    bot = _bot_with(module.read)

    copies = bot * 2

    assert len(copies) == 2
