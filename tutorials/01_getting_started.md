# Getting Started with bots

This tutorial takes you from an empty environment to a bot that calls a function you wrote.

## Prerequisites

- Python 3.12 or newer
- An Anthropic API key
- Basic Python and command-line experience

## Step 1: Install

```bash
pip install git+https://github.com/benbuzz790/bots.git
```

If you have cloned the repository instead, run this from its root:

```bash
pip install -r requirements.txt
pip install -e .
```

## Step 2: Set your API key

macOS or Linux:

```bash
export ANTHROPIC_API_KEY="your-key-here"
```

Windows PowerShell:

```powershell
$env:ANTHROPIC_API_KEY="your-key-here"
```

## Step 3: Create a bot with a tool

A tool is an ordinary Python function. The bot learns the tool's parameters from the signature and learns when to use it from the docstring, so write both with care.

Save this as `hello_bot.py`:

```python
from bots import AnthropicBot


def greet(name: str) -> str:
    """Greet a person by name.

    Use when the user asks to be greeted.

    Parameters:
        name (str): The name of the person to greet.

    Returns:
        str: A message that says the greeting was sent.
    """
    print(f"Hello, {name}! Welcome to bots.")
    return "greeting sent successfully"


if __name__ == "__main__":
    my_bot = AnthropicBot(name="HelloBot")
    my_bot.add_tools(greet)

    reply = my_bot.respond("My name is Ben. Greet me.")
    print(reply)
```

`AnthropicBot()` uses the latest Claude Sonnet. To choose a model yourself, pass `model_engine`, for example `AnthropicBot(model_engine=Engines.CLAUDE46_SONNET)` with `from bots import Engines`.

## Step 4: Run it

```bash
python hello_bot.py
```

You see two things: the line printed by `greet` when the bot calls it, then the bot's reply.

```text
Hello, Ben! Welcome to bots.
I'll greet you now, Ben!
```

The reply changes from run to run. `respond` is one turn: it runs the tool but does not ask the model for a final answer afterwards. So the reply is what the model said before the tool ran, and if the model said nothing and only called the tool, the reply is the placeholder `~`. To let a bot continue after its tools run, use `prompt_while` from `bots.flows.functional_prompts`.

## Step 5: Keep the bot

`save` writes the bot, its conversation, and its tools to one file. `load` brings it back where it stopped.

`my_bot` exists only while `hello_bot.py` runs. Add the save call at the end of `hello_bot.py`, under `print(reply)`, and run the script again:

```python
    my_bot.save("hello.bot")
```

Then load the file in a later session, for example in a new script:

```python
import bots

same_bot = bots.load("hello.bot")
print(same_bot.respond("Greet my friend Ada too."))
```

## Next Steps

- [Installation and Quick Start](../docs/installation_quickstart.md): tool modules, functional prompts, and the CLI
- [Functional Prompts Primer](../docs/functional_prompt_primer.md): chains, branches, and loops
- [CLI Primer](../docs/CLI_PRIMER.md): the interactive terminal
- The scripts in the `examples/` directory
