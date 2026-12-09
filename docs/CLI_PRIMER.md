# CLI Primer

The `bots` CLI is an interactive terminal for working with an agent, much like other coding assistants, with one structural difference: the conversation is a tree you can navigate, not a flat transcript you can only scroll. You chat with the bot normally, and you use slash commands to move around that tree, save and restore state, and run the functional prompts from the library without writing any Python.

The reason for the tree is that real work branches. You try one approach, it stalls, and you want to back up and try another without dragging the dead end into everything that follows. In a flat chat you'd either lose the earlier state or pollute the context. Here you return to any earlier point and branch off cleanly; the bot only ever sees the path from the root to where you currently stand.

## Launching

Start a fresh bot:

```bash
python -m bots.dev.cli
```

Or open one you saved earlier, with its whole conversation, tools, and configuration intact:

```bash
python -m bots.dev.cli path/to/mybot.bot
```

The file argument can omit the `.bot` extension. The bot resumes at the node where it was saved.

Once inside, type a message to talk to the bot, type a slash command to control the session, and type `/exit` to quit. Type `/help` at any time for the full command list.

You can put one command at the end of a message. The CLI sends the message first, then runs the command, so `Fix the failing tests /auto` sends the task and then lets the bot work on its own. Only a registered command counts: a message that ends in something like `/usr/bin` is sent as plain text.

Press Ctrl+C to interrupt the bot and return to the prompt. The tools that already finished keep their results, the rest are recorded as cancelled, and the conversation stays valid. You can keep chatting from there.

A bot from `/load`, or one the CLI restored from a backup (after `/restore`, `/undo` or a failed message), runs its response in a worker thread. Ctrl+C is passed on to that thread, and the CLI waits for it to stop before it gives you the prompt back. Python can deliver the interrupt only between steps of Python code, so a tool that is waiting on a slow command or a network call stops only when that call returns. If the worker is still running after 2 seconds, the CLI says so. Press Ctrl+C a second time to stop waiting: the CLI then warns that the tool is still running in the background and can still change files.

If a message fails (an API error, for example), the CLI prints the error and tries to restore the bot from its automatic backup. Normally that puts the conversation back as it was before the message. There are three limits. The CLI keeps one backup, and if the backup before this message could not be taken, the restore uses the older one, so you lose what happened in between. The restore itself can fail, and the CLI says so. And both steps can be turned off with `/config set auto_backup false` or `/config set auto_restore_on_error false`. For work you cannot lose, use `/save`.

## Moving around the tree

You are always positioned at one node. The basic moves walk the immediate neighborhood: `/up` goes back to the previous message, `/down` moves forward to a reply (it asks which one if the node has several), and `/left` and `/right` step between sibling branches at the same level. `/root` jumps all the way back to the start of the conversation.

`/up` is effectively an undo for the conversation, though not for anything the bot did to your filesystem. A common rhythm is to send a task, dislike the result, `/up` to before it, and try a different phrasing:

```text
You: Refactor this using inheritance.
Bot: [does something you don't like]
You: /up
You: Refactor this using composition instead.
```

When the tree gets deep, two commands jump between the points that matter. `/lastfork` moves up to the nearest node that has more than one reply, and `/nextfork` searches downward to the next one. Forks are where you made a choice, so these let you hop between decision points instead of stepping one node at a time.

`/label` turns a node into a named bookmark. Run it bare to list your labels. Give it a new name to bookmark the current node; give it a name that already exists to jump back to that node:

```text
/label                    # list all labels
/label baseline           # bookmark the current node as "baseline"
/label baseline           # later: "baseline" exists, so this jumps back to it
```

Labels make branching explorations manageable: bookmark a hard-won state, try something risky, and return instantly if it doesn't work out.

`/leaf` shows the endpoints of the tree, that is, every branch you've carried to a conclusion. Run it bare to list the leaves with previews, or give it a number to jump to one:

```text
/leaf        # list every endpoint below you
/leaf 2      # jump to leaf #2
```

## Letting the bot work on its own

`/auto` turns the current bot loose. The CLI sends "ok" for you, and keeps sending it after every reply that used a tool, until the bot responds without using one. This is the interactive twin of the `prompt_while` pattern, and it's how you hand off a multi-step job. Press ESC to interrupt.

```text
You: Find and fix every failing test in this repo.
Bot: [runs the tests, starts on the first failure]
You: /auto
Bot: [fixes one, runs the tests again, continues...]
Bot: All tests pass now.   # no tool used, so /auto stops
```

On long jobs, `/auto` can also ask the bot to trim its own context. Set `remove_context_threshold` with `/config`; when the latest reply's prompt size (input plus cached tokens) is above it, the next message is "trim useless context" instead of "ok". After a trim request, the next three turns get the normal prompt. The threshold is off by default, and both prompts are configurable.

## Running functional prompts

The library's functional prompts are available without code through `/fp`, which opens a wizard. It lists the patterns, asks for the prompts each one needs, and asks for a stop condition where relevant. So you can run a parallel branch across three files, or a `prompt_while` loop on a single task, entirely from the terminal.

```text
You: /fp
System: Available functional prompts:
  ...
Select functional prompt (number or name): par_branch_while
Enter prompt_list (empty line to finish, ESC to cancel):
Prompt 1: Create a Flask endpoint for users
Prompt 2: Create a Flask endpoint for products
Prompt 3: Create a Flask endpoint for orders
Prompt 4:
Select condition (default: tool_not_used):
Enter continue_prompt (default: ok):
# the three endpoints are built in parallel, each as its own branch
```

`/broadcast_fp` is the same wizard applied to leaves. It lists the leaves below your current node, asks which ones you want (numbers, or `all`), then runs your chosen pattern from each selected leaf, one leaf at a time. When it finishes, you are back on the node where you started. The result says on how many leaves the pattern ran; if it failed on any leaf, it lists each failure with its error. A pattern that catches its own errors, such as `branch`, counts as failed on a leaf when any of its steps produced no response.

```text
You: /broadcast_fp
System: Found 3 leaf nodes: ...
Select leaves (comma-separated numbers or 'all'): all
Select functional prompt (number or name): single_prompt
Enter prompt: Add input validation and error handling.
# every endpoint gets the same treatment
System: Broadcast complete: single_prompt ran on 3 of 3 leaves
```

`/combine_leaves` merges the endpoints below your current node into one result using a recombinator. `concatenate` simply joins them; `llm_merge` has a bot synthesize them into a unified answer; `llm_vote` has a bot pick the best one; and `llm_judge` has a bot rank them with reasoning. Run it bare to list the recombinators, then again with a number or a name:

```text
You: /combine_leaves
System: Found 3 leaves to combine.
Available recombinators:
  1. concatenate
  2. llm_judge
  3. llm_vote
  4. llm_merge
You: /combine_leaves llm_merge
Bot: [a single review synthesized from all the branches]
```

The two functional prompts that need Python arguments, `prompt_for` and `par_dispatch`, are not in the wizard.

## Saving, loading, and undoing

`/save` writes the whole bot to a `.bot` file, including the entire conversation tree, every tool as source code, and the configuration; `/load` restores it. Loading puts you back on the node where the bot was saved, even if the tree has other branches below or beside it, and every label in the tree works again, including labels on nodes above that one. (Files saved by older versions don't record that position; they open at the most recent reply.) Both commands prompt for the filename: `/save` asks for a name (`.bot` is added if missing), and `/load` lists the `.bot` files in the current directory and accepts a filename or a number from that list.

```text
/save
Save filename (without extension): my_helper
/load
Load filename (or number from list): 1
```

For lighter-weight safety within a session, the CLI keeps one backup of the bot state. It takes the backup automatically before each of your messages and before `/fp`, `/broadcast_fp`, `/combine_leaves`, `/auto`, and `/load`. `/backup` takes one on demand, `/backup_info` reports what's stored, and `/restore` rolls back to it. `/undo` is a shorthand for `/restore`, handy right after a step you'd rather take back.

If the bot is editing real files, `/auto_stash` adds a layer of protection by creating a git stash before each of your messages, with an AI-generated description, so you can experiment and roll the working tree back. The stash includes new files that git does not track yet (`git stash push -u`); files that `.gitignore` excludes are not included. The CLI tells you each time it creates a stash. `/load_stash` applies a specific stash by index or by part of its name.

`/load_stash` runs `git stash apply` on the working tree as it is now. It does not first put the tree back to an earlier state. If your current edits touch the same lines as the stash, git rejects the apply or leaves conflict markers, and the CLI shows the git error. To keep your current edits, commit them or run `git stash push` yourself before you use `/load_stash`. The stash stays in the list after it is applied.

If the stash holds a new file and a different file of the same name now exists, `/load_stash` renames the existing file to `<name>.before-stash` before it applies the stash, and lists each renamed file, also when the apply then fails. A file that is identical to the stashed one is simply replaced. A path inside a directory that is a link (a symlink or junction) is left alone, so a file outside the working tree is never removed or renamed; git then refuses that path.

```text
/auto_stash          # toggle automatic git stashing on
/load_stash 0        # apply the most recent stash to the working tree
```

## A reusable prompt library

Prompts you type often can be saved and recalled. `/s` saves a prompt (your last message, or text you give it), and `/p` searches your saved prompts and pre-fills the match into your input so you can edit it before sending. `/r` lists your most recent prompts and pre-fills the one you pick, and `/d` deletes one.

```text
/s Review this code for race conditions and report each with a line number.
/p race            # find and pre-fill the saved "race conditions" prompt
```

## Tools and models

`/add_tool` loads a Python file's functions into the running bot as tools, so you can extend a bot mid-session without restarting. Add `::name` to load a single function. `/models` prints every current model the library knows, with its provider, a rough capability rating, its output-token limit, and its cost. `/switch` changes the current bot's model; with no argument it lists the models available from the current provider, and with a number from that list or a model name it switches. Retired models are not listed and cannot be selected.

```text
/add_tool my_tools.py            # every function in the file
/add_tool my_tools.py::lookup    # just one
/models              # see everything available, with cost and capability
/switch              # list this provider's models
/switch all          # list every provider's models
/switch claude-opus-4-6
```

A new session starts on the latest Claude Sonnet, which the CLI looks up from the Anthropic API when it starts.

## Display and configuration

By default the CLI is verbose: it shows each tool request with its arguments, the tool's result, and the API metrics (tokens, cost, duration) after every response, which is what you want while learning or debugging. `/quiet` hides all of that and shows only the bot's replies, and `/verbose` turns it back on. `/clear` clears the screen. `/config` shows the session settings, and `/config set <setting> <value>` changes one, for example `/config set max_tokens 32000`. To turn colors off, use `/config set color never`, or start the CLI with `--no-color`. See [Cost Tracking](observability/COST_TRACKING.md) for what the metrics mean.

## A worked example

Suppose you want to review a codebase from several angles and then merge the findings. Read the code once, bookmark that state, fan out into independent reviews, then recombine them:

```text
You: Read every Python file under src/ and get oriented.
Bot: [reads the files]
You: /label loaded

You: /fp
Select functional prompt (number or name): branch
Prompt 1: Review for security vulnerabilities.
Prompt 2: Review for performance problems.
Prompt 3: Review for maintainability.
Prompt 4:
# three independent reviews, each from the same loaded context

You: /leaf            # browse the three reviews
You: /label loaded   # "loaded" exists, so this jumps back
You: /combine_leaves llm_merge
Bot: [one prioritized review combining all three perspectives]
```

The shared "loaded" context was paid for once, the three reviews never contaminated each other, and the merge produced a single answer, all without leaving the terminal.

## Command reference

Navigation:

| Command | Effect |
| --- | --- |
| `/up`, `/down` | Move to the parent, or to a reply |
| `/left`, `/right` | Move between sibling branches |
| `/root` | Jump to the start of the conversation |
| `/lastfork`, `/nextfork` | Jump to the nearest branch point up or down |
| `/label [name]` | List labels; create one, or jump to it if it exists |
| `/leaf [n]` | List the endpoints, or jump to one |

Working with the bot:

| Command | Effect |
| --- | --- |
| `/auto` | Let the bot work until it stops using tools |
| `/fp` | Run a functional prompt via a wizard |
| `/broadcast_fp` | Apply a functional prompt to the leaves you select |
| `/combine_leaves [recombinator]` | List the recombinators, or merge the endpoints below you with one |

State and safety:

| Command | Effect |
| --- | --- |
| `/save`, `/load` | Save or load the whole bot (prompts for the file) |
| `/backup`, `/restore`, `/backup_info`, `/undo` | In-session state snapshots |
| `/auto_stash`, `/load_stash <id>` | Toggle git stashing before each message; apply a stash |

Prompts, tools, and models:

| Command | Effect |
| --- | --- |
| `/s`, `/p`, `/r`, `/d` | Save, find, list, and delete saved prompts |
| `/add_tool <file.py>[::name]` | Add a Python file's functions as tools |
| `/models`, `/switch [model]` | List models, or change the current one |

Display and session:

| Command | Effect |
| --- | --- |
| `/verbose`, `/quiet` | Show or hide tool details and metrics |
| `/clear`, `/config [set <setting> <value>]` | Clear the screen, or view/change settings |
| `/help`, `/exit` | Show all commands, or quit |
