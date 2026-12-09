"""CLI fixes that came out of the documentation review.



- /models shows star characters, not mojibake.

- /load says where the conversation resumes, and keeps labels on every node of

  the tree (not only on the saved node and the nodes below it).

- --help shows the real way to start the CLI.

"""

import glob
import os
from unittest.mock import patch

import pytest

import bots.dev.cli as cli_module
from bots.dev.cli import CLIContext, StateHandler, SystemHandler, parse_args
from bots.foundation.base import ConversationNode

STAR = "⭐"

# What UTF-8 text looks like after a wrong latin-1/cp1252 decode.

MOJIBAKE_MARKERS = ("â­", "â€", "é", "ðŸ", "�")


def _tree():
    """root -> a -> b -> c, plus a side branch root -> side."""

    root = ConversationNode(role="user", content="root")

    a = root._add_reply(role="assistant", content="a")

    b = a._add_reply(role="user", content="b")

    c = b._add_reply(role="assistant", content="c")

    side = root._add_reply(role="assistant", content="side")

    return root, a, b, c, side


def test_models_output_uses_star_characters():

    out = SystemHandler().models(None, CLIContext(), [])

    assert STAR in out

    for marker in MOJIBAKE_MARKERS:

        assert marker not in out


def test_dev_sources_have_no_mojibake():

    dev_dir = os.path.dirname(cli_module.__file__)

    for path in glob.glob(os.path.join(dev_dir, "*.py")):

        if os.path.basename(path) == "repair_mojibake_hook.py":

            continue  # holds mojibake patterns on purpose

        with open(path, encoding="utf-8") as f:

            text = f.read()

        for marker in MOJIBAKE_MARKERS:

            assert marker not in text, f"{path} contains mojibake {marker!r}"


def test_rebuild_labels_covers_nodes_above_the_cursor_and_other_branches():

    root, a, b, c, side = _tree()

    root.labels = ["start"]

    a.labels = ["plan"]

    c.labels = ["deep"]

    side.labels = ["alt"]

    context = CLIContext()

    StateHandler()._rebuild_labels(b, context)  # b is where the bot was saved

    assert context.labeled_nodes == {"start": root, "plan": a, "deep": c, "alt": side}


def test_load_keeps_labels_above_saved_node_and_reports_resume_point(tmp_path):

    root, a, b, c, side = _tree()

    a.labels = ["plan"]

    class FakeBot:

        conversation = b

        callbacks = None

    path = tmp_path / "saved.bot"

    path.write_text("{}")

    context = CLIContext()

    with patch("bots.dev.cli.Bot.load", return_value=FakeBot()), patch("bots.dev.bot_session.make_bot_interruptible"):

        result = StateHandler()._load_bot_from_file(str(path), context)

    assert result["type"] == "system", result

    assert context.labeled_nodes.get("plan") is a

    assert "most recent message" not in result["message"]

    assert "where it was saved" in result["message"]


def test_help_epilog_names_the_real_command(capsys):

    with patch("sys.argv", ["bots", "--help"]), pytest.raises(SystemExit):

        parse_args()

    out = capsys.readouterr().out

    assert "python -m bots.dev" in out

    assert "cli_combined" not in out
