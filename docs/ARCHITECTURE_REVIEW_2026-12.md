# Architecture review: bots at `main` 73d7e82 (December 2026)

This review is based on five read-only study sessions, each covering one area: foundation, tools, flows and CLI, observability/utils/testing, and everything outside `bots/`. I checked their high-severity claims against the code. The bug fixes are on the branch `fix/study-major-bugs`. This document covers structure only: what to reorganize, and in what order.

## 1. The short version

The idea behind bots is still its strongest asset: a conversation tree, functional prompts composed over that tree, and `branch_self`. The code around the idea has three structural problems. Most of the confirmed bugs come from one of them.

1. **There is no single agent loop.** Each provider runs the tool loop in its own way. Anthropic relies on `Bot._cvsn_respond`, while OpenAI and Gemini recurse inside their own `process_response`. The result: OpenAI loses tool calls after the first round, Gemini runs every tool twice, and Gemini never stores the function-call turn. Roadmap Item 8 (the `build_messages` refactor) is aimed at this, but it should be broader: *the loop belongs in the core, and providers should become small translation layers.*
2. **The tool schema doesn't match what tools expect.** Every provider declares every tool parameter as `"string"`. Only tools that use `@toolify` get their arguments converted to the right types, so a tool without it receives `delete_a_lot="False"`, which counts as true. The schema should be built from type hints once, at `add_tools` time, and the same conversion should run for every tool.
3. **Saving and copying a bot is done by rebuilding code.** A `.bot` file stores tool source plus dill-pickled globals and rebuilds them with `exec`. `deepcopy` goes through the same path, so it re-runs every tool module and changes `sys.path` without a lock. The `par_*` functions copy bots by saving them to one fixed temp file and loading it back. This causes the `_bot=None` bug in copied bots, the shared temp file in parallel runs, and the security problem: loading a `.bot` runs code, and its integrity hashes are stored in the same file. Conversation data and tool references should be stored separately. Tools should be referenced by import path, and `exec` should be opt-in.

Beyond those three, the packages depend on each other in the wrong direction, and two files have grown too large to maintain.

## 2. The current structure

| Package | Lines | What it really contains | Problem |
|---|---|---|---|
| `foundation/base.py` | 4,028 | conversation tree, `ToolHandler` (its exec path written out twice, with and without tracing), the exec-based tool rebuild, serialization, `Bot` | too many jobs in one file; copying goes through serialization |
| `foundation/*_bots.py` | 946, 599, 426 | providers, each with its own tool loop | the duplicated loop is behind most of the provider bugs |
| `foundation/models.py` | 369 | the model list (new in #270) | it imports `bots.testing`, and creating `AnthropicBot()` now calls the Anthropic API |
| `dev/cli.py` | 3,230 | input loop plus six handler classes | it imports `bot_session.py`, which imports it back; there's an unfinished second CLI (`cli_frontend.py`, `cli_modules/`) that only tests import, plus a tracked `cli.py.bak` |
| `dev/decorators.py` | 698 | `toolify`, `log_errors`, `debug_on_error` | production code living in `dev/`: all 10 tool modules import it |
| `flows/functional_prompts.py` | 1,626 | serial, parallel and broadcast prompts, conditions, and helpers | parallel functions copy bots through temp files; exceptions are swallowed |
| `tools/` | about 6,000 | `python_edit` (libcst) **and** `python_editing_tools` (ast, strips comments), `code_tools`, `markdown_edit`, `terminal_tools`, `self_tools` | two Python editors; three separate copies of BOM-safe file I/O; the shell is hard-wired to PowerShell 5.1 |
| `observability/` | about 1,900 | OpenTelemetry tracing, metrics, cost | depends on `foundation.model_registry` while foundation imports it (a cycle); its totals are module-level globals |

**Dependency directions that should be reversed:**
- `tools` imports `dev`, because the decorators live in `dev`.
- `foundation` imports `testing`, in `models.py:236`.
- `foundation` and `observability` import each other.
- `cli` and `bot_session` import each other.

## 3. The proposed structure

```
bots/
  core/                      # no provider SDKs, no CLI
    conversation.py          # ConversationNode, tree operations (from base.py)
    agent.py                 # Bot and the ONE respond/tool loop
    tools.py                 # ToolHandler and tool registry, schema built from type hints (absorbs toolify)
    persistence.py           # .bot format v2: JSON conversation and tool references; exec only if opted in
    clone.py                 # in-memory clone used by branch_self, par_* and broadcast (no temp files)
  providers/
    base.py                  # ProviderAdapter: build_request(), parse_response(), format_tool_results()
    anthropic.py  openai.py  gemini.py    # adapters only, about 200-300 lines each
    models.py                # model list; "latest" resolved lazily, with an offline fallback
  tools/
    io.py                    # the one BOM-safe read/write (roadmap Item 16)
    shell/                   # roadmap Item 38: ShellSession protocol, powershell.py, posix.py
    python_edit.py  code_tools.py  markdown_edit.py  self_tools.py  ...   # python_editing_tools removed
  flows/
    serial.py  parallel.py  broadcast.py  conditions.py  recombinators.py
  observability/             # depends only on core and providers.models
  cli/
    app.py                   # input loop
    commands/                # one module per handler class from today's cli.py
    session.py               # BotSession, with no import back into the CLI
  testing/                   # mocks; only tests import this
  dev/                       # only repo tooling: hooks, update_model_registry, pr_comment_parser
```

**Rules that keep the structure in place:**
- `core` imports nothing else from bots. `providers` imports `core`. `tools` and `flows` import `core`. `cli` can import anything. Nothing imports `testing` or `dev`.
- A provider adapter never runs tools and never recurses. It turns a request into an API call, and an API response into `(text, tool_calls, usage)`. The loop in `core/agent.py` runs the tools, attaches the results and decides whether to call again.
- All file writes go through `tools/io.py`, and all shell commands go through `tools/shell`.

**Compatibility:** keep `bots.foundation.*`, `bots.dev.decorators` and `bots.dev.cli` as thin re-export modules for a release or two. Make `.bot` v2 load v1 files, running the embedded source only when the caller passes something like `trust_code=True`.

## 4. The order to do it in

Each step can be released on its own and is tested before the next one starts.

1. **Move code with no behaviour change.**
   - Move `decorators.py` from `dev/` into `core/tools.py`, leaving a re-export behind.
   - Delete `cli.py.bak`, `python_editing_tools.py` (after checking its users), the unfinished `cli_modules`, and about 400 lines of dead code in `python_edit.py`.
   - Keep `bots/dev/cli_frontend.py` importable: `docs/CLI_FRONTEND_GUIDE.md` and the frontend tests import from it. If its contents move, leave a re-export module at that path.
   - Delete the stale `build/__editable__…` folder on disk.
2. **One agent loop (Item 8, widened).** Write `ProviderAdapter` and move each provider onto it, one at a time, behind the existing tests. Add a contract test that runs the same scripted two-round tool conversation through every adapter with a mock transport. That one test would have caught the OpenAI and Gemini bugs.
3. **Build the tool schema from type hints.** Every tool gets the same conversion of its arguments, so `toolify` is no longer optional. This is also most of what an MCP server needs (Item 13 phase 2), since MCP tool schemas are the same JSON Schema.
4. **Copy bots in memory, and the `.bot` v2 format.** Replace the temp-file copies in `par_*` and broadcast with `clone.py`. Store tools by import path.
5. **Split up the CLI.** Turn each handler class into a module under `cli/commands/`, and break the import cycle.
6. **Add the shell layer and POSIX support (Items 38 and 39).** Once `ShellSession` exists, this is mostly new code rather than edits, and it removes the sessions keyed by thread name.

Steps 2 and 3 give the most bug reduction for the effort. LiteLLM (Item 15) becomes "one more adapter" after step 2, rather than a parallel provider stack.

## 5. Notes on the roadmap

- `roadmap/ROADMAP.md` and `PROJECT_STATUS.md` were last updated on 2026-01-18 and read as if it's still Q1 2026. They say "no critical issues" and "clean separation of concerns", which the studies contradict.
- The Q1 2026 plans (cross-platform support, the multi-OS CI matrix, an MCP client, LiteLLM) never reached `main`. Unmerged work-in-progress exists for LiteLLM, MCP and CI, but none of it is on a branch.
- What did land since: piano and lazy moved out to their own repos (#264), the `meta_tools` refactor (#267), a docs rewrite (#269), and the model list (#270).
- **Suggested reordering:**
  - Put correctness and the core restructuring (steps 1–4 above) ahead of new integrations. MCP, LiteLLM and cross-platform support each get much cheaper once the adapter, the schema and the shell layer exist.
  - Fold Item 16 (one file-writing wrapper) and Item 8 into those steps.
  - The revenue items (documentation service, MRR targets) say nothing about what happened to them. Mark each one as current, paused or dropped, so the roadmap is honest again.
- **A new item worth adding:** a branch-level tree view, with one row per branch, titled by its self-prompt, showing its turn count. It's the same idea as Claude Code's session sidebar. The data is already in the `.bot` file. A `/tree` command that collapses linear runs would make large `branch_self` runs readable. Today the GUI and CLI list every single turn.
