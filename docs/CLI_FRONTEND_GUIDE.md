# CLI Frontend Guide

This guide explains how to put a different user interface on top of a bot: a log file, a GUI, a web page. It describes what the code does today.

## What exists

There are three pieces.

**`CLIFrontend`** (`bots/dev/cli_frontend.py`) is an abstract base class. It names the nine operations a user interface needs: six for display and three for input.

**`TerminalFrontend`** (same file) is the terminal implementation. It takes a `CLIConfig`, prints with ANSI colors, and obeys the `color` and `verbose` settings.

**`BotSession`** (`bots/dev/bot_session.py`) holds the bot, the command handlers, and the session state. Its interface is one method: `session.input(text)` takes a chat message or a slash command and returns a string.

One thing is not connected yet. The interactive CLI (`python -m bots.dev.cli`) does not send its output through a `CLIFrontend`. It reads with `input()` and prints through its own callbacks. Setting a `frontend` attribute on the CLI or its context has no effect. To use your own frontend, write the loop that drives it. The two ways to do that are shown below.

## The interface

```python
from typing import Any, Dict

from bots.dev.cli_frontend import CLIFrontend


class MyFrontend(CLIFrontend):
    def display_message(self, role: str, content: str) -> None: ...
    def display_system(self, message: str) -> None: ...
    def display_error(self, message: str) -> None: ...
    def display_metrics(self, metrics: Dict[str, Any]) -> None: ...
    def display_tool_call(self, name: str, args: Dict[str, Any]) -> None: ...
    def display_tool_result(self, name: str, result: str) -> None: ...
    def get_user_input(self, prompt: str = ">>> ") -> str: ...
    def get_multiline_input(self, prompt: str) -> str: ...
    def confirm(self, question: str) -> bool: ...
```

All nine methods are abstract, so a subclass must define every one. `CLIFrontend` has no constructor arguments; take whatever your frontend needs in your own `__init__`.

`display_metrics` receives a dict that can contain `input_tokens`, `output_tokens`, `cost`, `duration`, and, when session totals are known, `session_tokens` and `session_cost`.

## Option 1: drive a bot directly

[`examples/logging_frontend.py`](../examples/logging_frontend.py) is a complete, working frontend. `LoggingFrontend` writes every message, tool call, and tool result to a file and echoes it to the terminal. `run_logged_session` is the loop that connects it to a bot:

```python
from bots import AnthropicBot
from examples.logging_frontend import LoggingFrontend, run_logged_session

frontend = LoggingFrontend("session.log")
run_logged_session(AnthropicBot(), frontend)
```

The loop is short, and you can copy it for your own frontend. Each turn it:

1. Reads a line with `frontend.get_user_input()`.
2. Calls `bot.respond()`. The bot runs its own tool calls inside this call.
3. Reports the tool calls and results of that turn with `display_tool_call()` and `display_tool_result()`. It reads them from `bot.tool_handler.get_requests()` and `get_results()`.
4. Shows the reply with `display_message()`, or the exception with `display_error()`.

This option gives you chat only. It has no slash commands.

## Option 2: drive a BotSession

`BotSession` gives you the slash commands too. It does no terminal reading of its own for ordinary input:

```python
from bots.dev.bot_session import BotSession

session = BotSession()                 # or BotSession("mybot.bot")
frontend = MyFrontend()

while True:
    text = frontend.get_user_input("You: ")
    reply = session.input(text)
    if reply == "__EXIT__":            # the user typed /exit
        break
    frontend.display_message("assistant", reply)
```

`session.input()` returns:

- the bot's reply, for a chat message;
- the command's output, for a slash command;
- both, joined by a blank line, for a message that ends in a command (`fix the tests /auto`);
- the string `"__EXIT__"` for `/exit`.

After each call, `session.last_command_response` holds only the text that is not a bot reply: command output, a chat error with its recovery notice, and auto-stash messages. The interactive CLI displays that part and leaves replies to its real-time callbacks. A frontend that shows the return value of `input()` does not need it.

A chat error does not raise. The session tries to restore the bot from its automatic backup and returns `Chat error: ...` followed by the restore message. The restore is not guaranteed: it uses the one stored backup (which is older if the latest backup failed), it can fail, and `auto_backup` or `auto_restore_on_error` can be off. Read the restore message.

To get tool calls as they happen, give the bot a callbacks object (see [Callbacks](observability/CALLBACKS.md)) that calls your frontend from `on_tool_start` and `on_tool_complete`. `RealTimeDisplayCallbacks` in `bots/dev/cli.py` is the terminal version.

### Commands that still use the terminal

Some handlers ask their own questions with `input()` and `print()`. Under a non-terminal frontend these will block or print to stdout:

- `/save` and `/load` ask for a filename.
- `/fp` and `/broadcast_fp` run a wizard.
- `/p`, `/r`, and `/d` ask you to choose a prompt when the search is ambiguous or empty. `/d` also asks for confirmation when exactly one prompt matches.
- `/auto` reads the ESC key from the terminal.
- `/lastfork` and `/nextfork` print the content of the node they move to, and return only a status message.

The other commands only return text. [CLI Handler Return Format](HANDLER_RETURN_FORMAT.md) describes what handlers return.

## Testing a frontend

A frontend is an ordinary class, so test it directly:

```python
from examples.logging_frontend import LoggingFrontend


def test_messages_are_logged(tmp_path):
    log = tmp_path / "session.log"
    frontend = LoggingFrontend(str(log))

    frontend.display_message("user", "Hello")

    assert "USER: Hello" in log.read_text(encoding="utf-8")
```

To test a loop without API calls, use `MockBot` from `bots.testing` in place of a real bot.

## Writing handlers

When you add a command handler:

1. Return the output (a string, or a dict with `type` and `message`). Do not print it.
2. Avoid `input()` in new handlers; take the value from `args` instead, so the command works under any frontend.
3. Register the command in `BotSession.__init__` and add it to the `/help` text.
4. Add a test for it.
