# bots

**bots built bots.**

`bots` is a Python library for writing programs that use language models. A *bot* is a model together with its tools, its conversation history and its settings. You can save a bot to one file and load it again later.

The library works with Anthropic (Claude), OpenAI (GPT) and Google (Gemini) models through one interface.

## Contents

- [Install](#install)
- [Quick start](#quick-start)
- [The conversation tree](#the-conversation-tree)
- [The Bot interface](#the-bot-interface)
- [Providers and models](#providers-and-models)
- [Functional prompts](#functional-prompts)
- [The CLI](#the-cli)
- [Bots that manage their own context](#bots-that-manage-their-own-context)
- [Architecture](#architecture)
- [Documentation](#documentation)

## Install

You need Python 3.12 or newer.

```bash
pip install git+https://github.com/benbuzz790/bots.git
```

Set the API key for the provider you use:

```bash
export ANTHROPIC_API_KEY="..."   # Claude
export OPENAI_API_KEY="..."      # GPT
export GOOGLE_API_KEY="..."      # Gemini (GEMINI_API_KEY also works)
```

On Windows PowerShell, use `$env:ANTHROPIC_API_KEY = "..."`.

The [Installation and Quick Start guide](docs/installation_quickstart.md) has the development setup and a longer tour.

## Quick start

```python
from bots import AnthropicBot
from bots.flows import functional_prompts as fp
import bots.tools.code_tools as code_tools

bot = AnthropicBot()                 # reads ANTHROPIC_API_KEY
bot.add_tools(code_tools)            # the bot can now read and edit files

# Let the bot work, turn after turn, until it stops calling tools
responses, nodes = fp.prompt_while(bot, "Create a Flask app in app.py with a /health route.")
print(responses[-1])

bot.save("flask_helper.bot")         # keep the bot, its tools and the conversation
```

## The conversation tree

Most libraries store a conversation as a list of messages. `bots` stores it as a tree. Each message is a node. A reply is a child of the message it answers. You can move to any node and continue from there.

This gives you three things:

- **A way back.** If an approach fails, go back to an earlier node and try another one. The failed attempt stays in the tree, but the model does not see it.
- **Clean context.** The model sees only the path from the root to the current node. Other branches do not affect it.
- **Parallel work.** Build shared context once, then start several branches from that point. Each branch has the shared context and does its own work.

`bot.conversation` is the current node. Each node has `parent`, `replies` and `content`.

## The Bot interface

A bot does four things: it responds, it uses tools, it saves and loads, and it makes copies of itself.

### Respond

`respond` sends a message and returns the model's reply as text. If the reply calls tools, `respond` runs them and stores the results in the conversation.

`respond` is one turn. It does not send the tool results back for a final answer. If the reply was only a tool call, the returned text is the placeholder `~`. To let the bot continue until the work is done, use [`prompt_while`](#the-agent-loop-prompt_while).

```python
from bots import AnthropicBot

bot = AnthropicBot()
answer = bot.respond("What is the time complexity of quicksort?")
```

The constructor has defaults for everything. Set only what you need:

```python
from bots import AnthropicBot, Engines

bot = AnthropicBot(
    model_engine=Engines.CLAUDE46_SONNET,
    max_tokens=8000,
    name="reviewer",
    autosave=False,
)
```

| Argument | Default | Meaning |
|---|---|---|
| `model_engine` | `Engines.CLAUDE_SONNET_LATEST` | The model to use. See [Providers and models](#providers-and-models). |
| `max_tokens` | `32000` | Maximum length of one response. |
| `temperature` | `0.3` | Randomness of the response. It is sent only if the model and the installed SDK accept it. Recent Claude models and version 2 of the `anthropic` SDK do not. |
| `thinking` | `None` | `AnthropicBot` only. The `thinking` setting, sent unchanged, for example `{"type": "adaptive"}` or `{"type": "disabled"}`. `None` leaves it out of the request, so the model's default applies. |
| `effort` | `None` | `AnthropicBot` only. `"low"`, `"medium"`, `"high"`, `"xhigh"` or `"max"`, sent as `output_config={"effort": ...}`. Lower effort uses fewer thinking and output tokens. `None` leaves it out, so the model's default applies. Models accept different values; the API returns an error for a value the model does not accept. |
| `name` | `"Claude"` | Name of the bot. Used in file names. |
| `autosave` | `True` | Save the bot to `quicksave.bot` in the current directory after each response. |
| `api_key` | `None` | API key. If `None`, the bot reads the environment variable. |

### Use tools

A tool is a Python function. Give the function to the bot and the bot can call it. You do not write a schema.

- The function signature becomes the tool parameters.
- The docstring becomes the description that the model reads. Write it for the model: say what the tool does and when to use it.
- The return value should be a string.

```python
def get_stock_price(ticker: str) -> str:
    """Look up the latest closing price for a stock ticker.

    Use when the user asks about the share price of a company.

    Parameters:
        ticker (str): The stock symbol, for example "AAPL".

    Returns:
        str: The price, or an error message.
    """
    ...

bot.add_tools(get_stock_price)
bot.respond("How much is Apple trading at?")   # the bot calls get_stock_price
```

`add_tools` accepts a function, a list of functions, a module, or the path to a `.py` file. You can mix these in one call. If you pass a module, the bot gets every public function that the module defines.

The library includes these tool modules in `bots.tools`:

| Module | Tools |
|---|---|
| `code_tools` | `view`, `view_dir`, `patch_edit` |
| `python_edit` | `python_view`, `python_edit` (edit Python by class and function, not by line) |
| `markdown_edit` | `markdown_view`, `markdown_edit` (edit Markdown by heading) |
| `terminal_tools` | `execute_powershell` and encoding repair tools |
| `python_execution_tool` | `execute_python` |
| `web_tool` | `web_search` |
| `self_tools` | `branch_self`, `subagent`, `add_tools`, `remove_context` |

### Save and load

`save` writes the bot to one `.bot` file. The file contains the full conversation tree, the source code of every tool, and the settings. It does not contain your API key.

```python
import bots

bot.respond("Read every file in this repo and summarize the architecture.")
bot.save("repo_expert.bot")

# Later, or on another machine
expert = bots.load("repo_expert.bot")
expert.respond("Now write integration tests for the payment module.")
```

A loaded bot continues from the node where it was saved, with its tools ready to use.

Save a bot after it has learned something expensive, such as the layout of a codebase. Then start later sessions from that file.

One limit: a `.bot` file can hold only module-level values that can be serialized. A value that cannot be (an open connection, for example) is left out. If a tool reads that value, `save` raises a `ValueError` that names it instead. Create such values inside the tool function.

### Copy

Multiply a bot by an integer to get that many independent copies. Each copy has the same settings, tools and conversation.

```python
team = expert * 5   # five copies; each one already knows the repo
```

### Chat

`chat` starts an interactive loop in the terminal and shows each tool call. Type `/exit` to stop. For more control, use [the CLI](#the-cli).

```python
bot.chat()
```

## Providers and models

Each provider has a bot class. All three classes have the same interface, so you change provider by changing the constructor.

| Provider | Class | Import | Default model | Key variable |
|---|---|---|---|---|
| Anthropic | `AnthropicBot` | `from bots import AnthropicBot` | `CLAUDE_SONNET_LATEST` | `ANTHROPIC_API_KEY` |
| OpenAI | `ChatGPT_Bot` | `from bots import ChatGPT_Bot` | `GPT41` | `OPENAI_API_KEY` |
| Google | `GeminiBot` | `from bots import GeminiBot` | `GEMINI25_FLASH` | `GOOGLE_API_KEY` or `GEMINI_API_KEY` |

Models are members of `Engines` (also available as `Model`), defined in [`bots/foundation/models.py`](bots/foundation/models.py). Each entry holds the model ID, the token limit and the prices.

- **Latest shortcuts.** `CLAUDE_HAIKU_LATEST`, `CLAUDE_SONNET_LATEST` and `CLAUDE_OPUS_LATEST` are not model IDs. When you create a bot, the library asks the Anthropic API for the newest model in that family. This needs an API key and a network connection.
- **Retired models.** If you ask for a model that the provider has retired, the library raises `ModelResolutionError` when you create the bot, not later when the API call fails.

## Functional prompts

One `respond` call is one turn. Most tasks need many turns in a known pattern: continue until the work is done, do steps in order, or try several approaches. A *functional prompt* is a function that runs one of these patterns. You supply the prompts; the function supplies the structure.

```python
from bots.flows import functional_prompts as fp
```

A functional prompt returns two values: the responses, and the conversation nodes that hold them. There are two exceptions. `recombine` and `tree_of_thought` return one response and one node. `par_dispatch` takes a list of bots and returns a list with one `(response, node)` pair for each bot.

| Function | Pattern |
|---|---|
| `prompt_while` | Send a prompt, then continue until a stop condition is true. |
| `chain` | Send prompts in order in one conversation. |
| `chain_while` | Like `chain`, but each step continues until its stop condition is true. |
| `branch` | Start one branch per prompt from the current node. |
| `branch_while` | Like `branch`, but each branch continues until its stop condition is true. |
| `par_branch`, `par_branch_while` | The same as `branch` and `branch_while`, with the branches running at the same time. |
| `recombine` | Merge the results of several branches into one answer. |
| `tree_of_thought` | Branch, work on each branch, then recombine. |
| `broadcast_to_leaves` | Send one prompt to every leaf of the tree. |
| `par_dispatch` | Run one functional prompt on several bots at the same time. |

### The agent loop: `prompt_while`

`prompt_while` is the most important pattern. It sends your prompt. Then it sends `continue_prompt` again and again until `stop_condition` returns true.

The default stop condition is `fp.conditions.tool_not_used`: stop when the bot answers without calling a tool. This is the usual agent loop. The bot works with its tools, and stops when it has nothing more to do.

```python
responses, nodes = fp.prompt_while(
    bot,
    "Fix every failing test in this project.",
    continue_prompt="ok",
    stop_condition=fp.conditions.tool_not_used,
)
```

Other built-in conditions are `tool_used`, `said_DONE`, `said_READY`, `error_in_response`, `no_new_tools_used` and `five_iterations`.

### Steps in order: `chain` and `chain_while`

`chain` sends each prompt after the previous one, in the same conversation.

```python
responses, nodes = fp.chain(bot, [
    "Read the important .md files in this repo.",
    "Run the test suite.",
    "Write a short report of what fails and why.",
])
```

With `chain_while`, each step runs its own agent loop before the next step starts.

```python
responses, nodes = fp.chain_while(bot, [
    "Read the key modules.",
    "Run the tests.",
    "Open one issue for each distinct failure.",
], stop_condition=fp.conditions.tool_not_used)
```

### Several approaches: `branch` and `par_branch_while`

`branch` starts one conversation branch per prompt. Every branch starts with the same context. The branches do not see each other.

```python
responses, nodes = fp.branch(bot, [
    "Review this module for security problems.",
    "Review this module for performance problems.",
    "Review this module for readability problems.",
])
```

`par_branch_while` runs the branches at the same time, and each branch continues until it is done.

```python
responses, nodes = fp.par_branch_while(bot, [
    "Refactor auth.py until it is clean.",
    "Refactor api.py until it is clean.",
    "Refactor data.py until it is clean.",
], stop_condition=fp.conditions.tool_not_used)
```

You can combine these functions. The [Functional Prompts Primer](docs/functional_prompt_primer.md) describes all of them.

### Prompts and conditions are functions

`continue_prompt` can be a string or a function `(bot, iteration) -> str`. `stop_condition` is a function `(bot) -> bool`. Because they are ordinary functions, they can do anything, including calling another bot.

[`examples/20_questions.py`](examples/20_questions.py) uses this to make a game with two bots. The first bot asks yes-or-no questions. The `continue_prompt` function creates a second, cheaper bot that knows the secret word and answers each question. That answer becomes the next prompt for the first bot.

```python
from bots import AnthropicBot, Engines
from bots.flows.functional_prompts import prompt_while

word = input("Pick a thing: ")
guesser = AnthropicBot(model_engine=Engines.CLAUDE46_SONNET, autosave=False)

def judge(bot, iteration):
    """Continue prompt: a new judge bot answers the guesser's latest question."""
    arbiter = AnthropicBot(model_engine=Engines.CLAUDE45_HAIKU, max_tokens=12, autosave=False)
    question = bot.conversation.content
    return arbiter.respond(
        f"You are a 20-questions judge. The secret thing is '{word}'. "
        f"Reply with only: yes, no, sometimes, 'I don't know', or 'you got it!'. "
        f"Here is the question: {question}"
    )

turns = 0

def solved(bot):
    """Stop condition: stop when the judge confirms the guess, or after 20 turns."""
    global turns
    turns += 1
    judges_answer = bot.conversation.parent.content if bot.conversation.parent else ""
    return "you got it" in judges_answer.lower() or turns > 20

prompt_while(
    guesser,
    "Let's play 20 questions. You ask, I answer. Ask your first yes/no question.",
    continue_prompt=judge,
    stop_condition=solved,
)
```

The library has no special support for this game. `prompt_while` runs its normal loop with the two functions you gave it. You can build a critic, a voting panel, or a negotiation between two bots in the same way.

## The CLI

The CLI is an interactive terminal session with a bot. The bot starts with tools to edit code, run commands and manage its own context. A new bot's system prompt records the date it was created, as `Instantiation date: YYYY-MM-DD`. The line is not updated later, so a loaded bot keeps the date it was created.

```bash
python -m bots.dev
```

Type a message to talk to the bot. Type a command that starts with `/` to control the session. Press Ctrl+C to interrupt the bot. The CLI sends the interrupt to the running tool call, and every tool call still gets a result, so the conversation stays valid. If a tool does not stop within 2 seconds, the CLI says so and keeps waiting. Press Ctrl+C again to stop waiting; the tool then continues in the background and can still change files.

| Commands | Purpose |
|---|---|
| `/up`, `/down`, `/left`, `/right`, `/root` | Move through the conversation tree. |
| `/label`, `/leaf`, `/lastfork`, `/nextfork` | Mark nodes and jump between them. |
| `/auto` | Let the bot work until it stops calling tools. |
| `/fp`, `/broadcast_fp`, `/combine_leaves` | Run functional prompts interactively. |
| `/save`, `/load`, `/backup`, `/restore`, `/undo` | Save, load and recover the session. |
| `/p`, `/s`, `/r`, `/d` | Load, save, list recent and delete stored prompts. |
| `/models`, `/switch`, `/config`, `/add_tool` | Change the model, the settings and the tools. |
| `/verbose`, `/quiet`, `/clear`, `/help`, `/exit` | Display and session control. |

`/help` lists every command. The [CLI Primer](docs/CLI_PRIMER.md) explains them.

## Bots that manage their own context

A bot can branch, copy and save itself. The `self_tools` module gives these abilities to the bot as tools, so the bot can manage its own context while it works:

- `branch_self` — split into parallel branches, one for each independent subtask.
- `subagent` — start a fresh bot (same model, settings and tools, empty conversation) for a self-contained task and get its final response. It does not see the caller's conversation, so the task must include the context it needs. Subagents nest at most two levels deep; a deeper call returns an error, so the subagent does the work itself.
- `add_tools` — load more tools from a file during a task.
- `remove_context` — remove parts of the history that are no longer needed.

In practice this appears to work well. See [`bots/tools/branch_self.md`](bots/tools/branch_self.md) for details.

## Architecture

The library has three layers. Each layer uses the layer below it.

| Layer | Package | Contents |
|---|---|---|
| Foundation | `bots.foundation` | The `Bot` class, the tool handler, the conversation tree, the model list, and one bot class per provider. |
| Flows | `bots.flows` | The functional prompts, with their conditions and recombinators. |
| Development | `bots.dev` | The CLI and the decorators. |

Tools are in `bots.tools`. Tracing, metrics and cost tracking are in `bots.observability`.

## Documentation

- [Installation and Quick Start](docs/installation_quickstart.md) — setup and a tour from basic to advanced use
- [CLI Primer](docs/CLI_PRIMER.md) — every command
- [Functional Prompts Primer](docs/functional_prompt_primer.md) — every pattern, with examples
- [Tool Handling](docs/tool_handling.md) — how tools are saved and restored
- [Python Edit Tool](bots/tools/python_edit.md) and [Branch Self Tool](bots/tools/branch_self.md)
- [Observability Setup](docs/observability/SETUP.md), [Cost Tracking](docs/observability/COST_TRACKING.md) and [Callbacks](docs/observability/CALLBACKS.md)
- [Architecture Review, December 2026](docs/ARCHITECTURE_REVIEW_2026-12.md) — known weaknesses and proposed changes
- [Contributing Guide](CONTRIBUTING.md) and [Testing Guide](tests/TESTING.md)
- [Changelog](CHANGELOG.md)

## Status and license

`bots` is under active development. People use it for real work, but interfaces can change.

MIT license. See [LICENSE.txt](LICENSE.txt).
