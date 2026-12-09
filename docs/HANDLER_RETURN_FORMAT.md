# CLI Handler Return Format

## Overview

A CLI command is a handler method with this signature:

```python
def command(self, bot: Bot, context: CLIContext, args: List[str]) -> str | dict | tuple
```

A handler returns its output. It does not print it. The navigation handlers are an exception: `/lastfork`, `/nextfork` and the other commands that move through the tree print the content of the node they arrive at, and return only a status line. `BotSession._handle_command` (in `bots/dev/bot_session.py`) turns the return value into one string, and the CLI prints that string as system text. This keeps the handlers usable from a session that has no terminal.

The handler classes are in `bots/dev/cli.py`.

## Return Types

### String

Most handlers return a string. It is shown as it is.

```python
def backup_info(self, bot, context, args) -> str:
    return context.get_backup_info()
```

An empty string or `None` shows nothing.

### Dict

A dict has a `type` and the text. The text is read from `message` first, then from `content`.

```python
{"type": "system", "content": "At root - can't go up"}
{"type": "error", "message": "Error saving bot: ..."}
{"type": "message", "role": "assistant", "content": "..."}
```

The types in use are `system`, `error` and `message`. `_handle_command` formats a dict as `"[type] text"`, for example `[error] Error saving bot: ...`. If `type` is missing it is `system`.

### Tuple

Only the prompt handlers return a tuple: `(message, prefill_text)`. `BotSession` calls them through its own wrappers (`_handle_load_prompt`, `_handle_recent_prompts`), which return `message` and keep `prefill_text` as the text for the next input line. Do not return a tuple from any other handler: `_handle_command` would show it with `str()`.

## What Each Handler Class Returns

| Class | Methods | Returns |
|---|---|---|
| `ConversationHandler` | `up`, `down`, `left`, `right`, `root`, `label`, `leaf`, `combine_leaves` | Dict with `type` and `content` |
| `ConversationHandler` | `lastfork`, `nextfork` | String |
| `StateHandler` | `save`, `load` | Dict with `type` and `message` |
| `SystemHandler` | `help`, `verbose`, `quiet`, `config`, `auto`, `auto_stash`, `load_stash`, `add_tool`, `models`, `switch`, `clear` | String |
| `BackupHandler` | `backup`, `restore`, `backup_info`, `undo` | String |
| `DynamicFunctionalPromptHandler` | `execute`, `broadcast_fp` | String |
| `PromptHandler` | `save_prompt`, `delete_prompt` | String |
| `PromptHandler` | `load_prompt`, `recent_prompts` | Tuple `(message, prefill_text)` |

The two key names for the text (`content` and `message`) are a historical difference. Both work. Use `content` in new code.

## How the Output Reaches the Screen

1. `BotSession.input` finds the command and calls `_handle_command`.
2. `_handle_command` calls the handler and converts the return value to a string as described above.
3. If the handler raises, `_handle_command` returns `"Command error: ..."`. If a backup exists and `auto_restore_on_error` is on, it restores the backup and adds the restore message.
4. The session stores the text in `last_command_response`. The CLI prints it once with `_display_command_output`.

All command output is printed in the system colour. The `type` of a dict appears only as the `[type]` prefix.

Chat replies do not use this path. The real-time callbacks print them while the bot works. Chat errors and auto-stash messages are added to the command output so that they are still shown.

`bots/dev/cli_frontend.py` defines a `CLIFrontend` interface with `display_system`, `display_error` and similar methods. The command path above does not call it. See [CLI_FRONTEND_GUIDE.md](CLI_FRONTEND_GUIDE.md).

## Guidelines for New Handlers

1. Return the output. Do not print it.
2. Return a string for a plain result. Return a dict with `type: "error"` for a failure, so the output is marked `[error]`.
3. Take simple input from `args`.
4. Interactive input is acceptable where a command needs several answers. `StateHandler.save` asks for a file name, and `DynamicFunctionalPromptHandler.execute` runs a wizard with `print()` and `input()`. A command that does this cannot run in a session without a terminal.
5. Test the return value:

```python
def test_my_handler_returns_error_dict():
    result = MyHandler().my_method(bot, context, [])
    assert result["type"] == "error"
```
