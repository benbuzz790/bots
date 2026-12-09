"""Regression tests for CLI / BotSession bugs found in the 2026-12 study.

Covers:
- a trailing "/word" that is not a registered command is sent as chat, not run
- the /p and /r prefill reaches the next input prompt
- a chat reply followed by a command is not printed twice
- /auto does not overwrite the saved (cooked) terminal settings with raw ones

No network: BotSession is built with auto_initialize=False and chat is stubbed.
Input is injected by shadowing ``input`` in the bots.dev.cli module namespace,
never by patching builtins.input (see tests/TEST_PATCHING_HARD_WALL.md).
"""

import types

import pytest

import bots.dev.cli as cli_module
from bots.dev.bot_session import BotSession


@pytest.fixture
def session():
    s = BotSession(auto_initialize=False)
    s.context.bot_instance = object()  # any truthy bot; chat is stubbed below
    s.chat_calls = []

    def fake_chat(bot, text):
        s.chat_calls.append(text)
        return f"reply to: {text}"

    s._handle_chat = fake_chat
    return s


# --- 1. trailing "/word" -------------------------------------------------------


def test_trailing_non_command_word_is_sent_as_chat(session):
    result = session.input("see /usr/bin")
    assert session.chat_calls == ["see /usr/bin"]
    assert "Unrecognized command" not in result


def test_trailing_registered_command_still_runs(session):
    ran = []
    session.commands["/help"] = lambda bot, ctx, args: ran.append(args) or "help text"
    result = session.input("hello there /help")
    assert session.chat_calls == ["hello there"]
    assert ran == [[]]
    assert "help text" in result


# --- 3. no double print ---------------------------------------------------------


def test_last_command_response_excludes_chat(session):
    session.commands["/help"] = lambda bot, ctx, args: "help text"
    session.input("hello /help")
    assert session.last_command_response == "help text"
    session.input("just chatting / here")
    assert session.last_command_response == ""
    session.input("/help")
    assert session.last_command_response == "help text"


def test_cli_displays_only_command_output_once(session, monkeypatch):
    shown = []
    monkeypatch.setattr(cli_module, "pretty", lambda text, *a, **k: shown.append(text))
    session.commands["/help"] = lambda bot, ctx, args: "help text"
    cli = cli_module.CLI.__new__(cli_module.CLI)
    cli.session = session
    cli.context = session.context

    session.input("hello /help")
    cli._display_command_output()
    assert shown == ["help text"]  # the chat reply was shown by callbacks, not again

    shown.clear()
    session.input("a / b")  # chat only, contains " /"
    cli._display_command_output()
    assert shown == []


# --- 2. prefill -----------------------------------------------------------------


def _cli_with(session):
    cli = cli_module.CLI.__new__(cli_module.CLI)
    cli.session = session
    cli.context = session.context
    return cli


def test_prefill_without_readline_enter_accepts_it(session, monkeypatch, capsys):
    monkeypatch.setattr(cli_module, "HAS_READLINE", False)
    monkeypatch.setattr(cli_module, "input", lambda prompt="": "", raising=False)
    cli = _cli_with(session)
    session.pending_prefill = "saved prompt text"

    result = cli._get_user_input(">>> ")

    assert result == "saved prompt text"
    assert session.pending_prefill is None
    assert "saved prompt text" in capsys.readouterr().out


def test_prefill_without_readline_typed_text_wins(session, monkeypatch):
    monkeypatch.setattr(cli_module, "HAS_READLINE", False)
    monkeypatch.setattr(cli_module, "input", lambda prompt="": "edited", raising=False)
    cli = _cli_with(session)
    session.pending_prefill = "saved prompt text"
    assert cli._get_user_input(">>> ") == "edited"
    assert session.pending_prefill is None


def test_prefill_with_readline_uses_startup_hook(session, monkeypatch):
    hooks = []
    fake_readline = types.SimpleNamespace(
        set_startup_hook=lambda h=None: hooks.append(h),
        insert_text=lambda t: hooks.append(("insert", t)),
        redisplay=lambda: None,
    )
    monkeypatch.setattr(cli_module, "HAS_READLINE", True)
    monkeypatch.setattr(cli_module, "readline", fake_readline, raising=False)

    def fake_input(prompt=""):
        hooks[0]()  # readline would call the startup hook here
        return "saved prompt text"

    monkeypatch.setattr(cli_module, "input", fake_input, raising=False)
    cli = _cli_with(session)
    session.pending_prefill = "saved prompt text"

    assert cli._get_user_input(">>> ") == "saved prompt text"
    assert ("insert", "saved prompt text") in hooks
    assert hooks[-1] is None  # hook cleared afterwards
    assert session.pending_prefill is None


def test_no_prefill_plain_input(session, monkeypatch):
    monkeypatch.setattr(cli_module, "input", lambda prompt="": "normal", raising=False)
    cli = _cli_with(session)
    assert cli._get_user_input(">>> ") == "normal"


def test_p_command_sets_prefill_consumed_by_next_input(session, monkeypatch):
    session.prompts.load_prompt = lambda bot, ctx, args: ("Loaded prompt: x", "the prompt")
    session.input("/p x")
    assert session.pending_prefill == "the prompt"
    monkeypatch.setattr(cli_module, "HAS_READLINE", False)
    monkeypatch.setattr(cli_module, "input", lambda prompt="": "", raising=False)
    assert _cli_with(session)._get_user_input(">>> ") == "the prompt"


# --- 4. /auto terminal settings ---------------------------------------------------


class _FakeTerminal:
    error = Exception
    TCSADRAIN = 1
    TCIOFLUSH = 2

    def __init__(self):
        self.state = "cooked"

    # termios API
    def tcgetattr(self, fd):
        return self.state

    def tcsetattr(self, fd, when, settings):
        self.state = settings

    def tcflush(self, *a):
        pass

    # tty API
    def setraw(self, fd):
        self.state = "raw"


def test_auto_does_not_overwrite_saved_cooked_settings(monkeypatch):
    term = _FakeTerminal()
    monkeypatch.setattr(cli_module.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli_module, "termios", term, raising=False)
    monkeypatch.setattr(cli_module, "tty", term, raising=False)
    monkeypatch.setattr(cli_module.sys, "stdin", types.SimpleNamespace(fileno=lambda: 0))
    monkeypatch.setattr(cli_module, "check_for_interrupt", lambda: True)

    context = cli_module.CLIContext()
    # What CLI.run does at startup: save the original (cooked) settings.
    context.old_terminal_settings = cli_module.setup_raw_mode()
    assert context.old_terminal_settings == "cooked"

    bot = types.SimpleNamespace(conversation=object())
    cli_module.SystemHandler().auto(bot, context, [])

    # The settings restored at /exit must still be the original cooked ones.
    assert context.old_terminal_settings == "cooked"
    cli_module.restore_terminal(context.old_terminal_settings)
    assert term.state == "cooked"
