"""Regression tests for CodeRabbit's third-round, summary-only comments on PR 271.

- MockBot tools that take _bot receive the bot.
- MockMailbox never reuses a supplied tool-call ID for a generated one.
- markdown_edit treats every parentless heading of the new content as outermost.
- execute_python runs star imports in statement order.
- _save_temp_copy removes its temp file when the save fails.
"""

import glob
import os
import tempfile

import pytest

from bots.flows import functional_prompts
from bots.testing.mock_bot import MockBot
from bots.tools.markdown_edit import _check_for_duplicate_headings
from bots.tools.python_execution_tool import execute_python


def test_mock_tool_taking_bot_receives_the_bot():
    bot = MockBot()
    seen = []

    def whoami(_bot=None):
        seen.append(_bot)
        return "ok"

    bot.add_mock_tool("whoami", whoami)
    bot.queue_tool_calls([{"name": "whoami", "parameters": {}}])
    bot.respond("go")

    assert seen == [bot]
    assert bot.conversation.pending_results[0]["content"] == "ok"


def test_mock_tool_requiring_bot_runs_with_empty_parameters():
    bot = MockBot()

    def needs_bot(_bot):
        return _bot.name

    bot.add_mock_tool("needs_bot", needs_bot)
    bot.queue_tool_calls([{"name": "needs_bot", "parameters": {}}])
    bot.respond("go")

    assert bot.conversation.pending_results[0]["content"] == bot.name


def test_generated_call_ids_skip_supplied_ids():
    bot = MockBot()
    bot.add_mock_tool("ping", lambda: "pong")
    bot.queue_tool_calls([{"name": "ping", "id": "mock_call_0"}, {"name": "ping"}])
    bot.respond("go")

    ids = [call["id"] for call in bot.conversation.tool_calls]
    assert ids[0] == "mock_call_0"
    assert ids[1] != "mock_call_0"
    assert len(bot.conversation.pending_results) == 2


def test_duplicate_supplied_call_ids_are_rejected():
    bot = MockBot()
    with pytest.raises(ValueError, match="Duplicate"):
        bot.queue_tool_calls([{"name": "ping", "id": "x"}, {"name": "ping", "id": "x"}])


def test_every_parentless_heading_of_new_content_replaces_its_duplicate():
    existing = ["# Doc", "", "## A", "old a", "", "# B", "old b", ""]
    new_content = "## A\nnew a\n\n# B\nnew b\n"

    result = _check_for_duplicate_headings(existing, new_content, target_heading=None)

    text = "\n".join(result)
    assert "old a" not in text  # "## A" comes before any "#" heading, so it is outermost
    assert "old b" not in text
    assert "# Doc" in text


def test_nested_heading_of_new_content_does_not_remove_unrelated_section():
    existing = ["# Other", "## Child", "keep me", "", "# B", "old b", ""]
    new_content = "# B\nnew b\n## Child\nnested under B\n"

    result = _check_for_duplicate_headings(existing, new_content, target_heading=None)

    text = "\n".join(result)
    assert "keep me" in text  # "## Child" is nested under "# B" in the new content
    assert "old b" not in text


def test_star_imports_run_in_statement_order():
    out = execute_python("from math import *\nprint(sqrt(4))\nfrom cmath import *\nprint(sqrt(-1))")
    assert out.split() == ["2.0", "1j"]


def test_star_import_honours_all():
    # json.__all__ exports dumps but not the private scanner module
    out = execute_python("from json import *\nprint(callable(dumps))\nprint('scanner' in globals())")
    assert out.split() == ["True", "False"]


def test_failed_temp_save_removes_the_file(monkeypatch):
    bot = MockBot()
    before = set(glob.glob(os.path.join(tempfile.gettempdir(), "bots_par_*.bot")))

    def boom(path):
        with open(path, "w") as f:
            f.write("partial")
        raise RuntimeError("save failed")

    monkeypatch.setattr(bot, "save", boom)
    with pytest.raises(RuntimeError, match="save failed"):
        functional_prompts._save_temp_copy(bot)

    after = set(glob.glob(os.path.join(tempfile.gettempdir(), "bots_par_*.bot")))
    assert after - before == set()
