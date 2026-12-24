# Changelog

All notable changes to this project will be documented in this file.

## [Unreleased]

- A tool can now make its own bot respond (`_bot.respond(...)`, or a functional prompt run on `_bot`). Before, the bot's cursor stayed on the nested exchange, so flows returned the wrong reply and the tool's result was stored where no call matched it:
  - `branch_self` with `recombine="llm_judge"` left a conversation in which every later message was rejected with a 400.
  - A nested `respond` was itself rejected, because the outer tool call had no result yet. It now gets a stand-in until the tool finishes.
  - Loops such as `prompt_while` stopped early, because the nested reply hid that a tool was used.
- Tool arguments that cannot be parsed (invalid JSON from an OpenAI model) give that call an error result instead of ending the turn.
- `par_branch` and `par_branch_while` keep the prompt in the tree when an OpenAI or Gemini bot uses a tool in a branch.
- Added Claude Sonnet 5.6 and Opus 5.6. `CLAUDE_SONNET_LATEST` failed once the API listed Sonnet 5.6, because the registry did not have it. Bots on that shortcut now use Sonnet 5.6, whose thinking cannot be turned off and whose default effort is `medium`, not `high`; pass `effort="high"` to keep the old level.
- Editing a conversation (`remove_context`, a changed system prompt, added tools) works on models that reject thinking blocks from before the edit: the request is resent with those blocks dropped.
- `AnthropicBot` takes `thinking` and `effort` (sent as `output_config.effort`), left out of the request when unset and saved with the bot. Thinking blocks in a reply are now sent back on the next request (#275).
- Moved the piano synthesizer and the `@lazy` decorators out to separate repositories; `@lazy` now lives in `lazy-impl` (#264).
- Refactored `meta_tools`: simpler `message_bot`, and `initialize_file_bot` takes a model choice (#267).
- Rewrote the README and the primers as narrative prose (#269).
- Added `bots/foundation/models.py` as the single source of truth for models, with "latest" aliases resolved from the Anthropic models API; `model_registry` is now a view built from it, plus the `update_model_registry` script and the `validate_models_hook` pre-commit hook (#270).
- Fixed the major bugs found in a study of the repository, and added `docs/ARCHITECTURE_REVIEW_2026-12.md` (#271):
  - **Packaging:** `.gitignore` rules hid `__init__.py`, `__main__.py` and logging modules, so a fresh clone lacked `bots.observability`, `bots.testing` and `python -m bots.dev`. These files are now tracked.
  - **Providers:** OpenAI keeps tool calls after the first round. Gemini runs each tool once and builds its client on first use. Anthropic retries only transient errors and sends `temperature` only if the model and the installed SDK accept it (version 2 of the `anthropic` SDK does not). The default `ChatGPT_Bot` model is `gpt-4.1`. The minimum `openai` version is 1.45.0.
  - **Save and load:** a save records the current conversation node and a load continues from it. Module globals that are not JSON are saved with dill. `save()` raises `ValueError` if a tool reads a list or dict global that cannot be saved. Imported functions no longer get the context of the tool module that imports them.
  - **Interrupts:** when `respond` runs in the main thread, Ctrl+C during a tool call records a result for every tool call, so the conversation stays valid. After `/load` or a restore from backup, the CLI runs `respond` in a worker thread: there, Ctrl+C returns to the prompt but does not stop a tool that is already running.
  - **Tools:** fixes to `branch_self`, `subagent`, `patch_edit`, `markdown_edit`, `python_edit` and the terminal tools. File tools remove only the BOM, not whitespace.
  - **Functional prompts:** `five_iterations`, `recombine` and `tree_of_thought` work. Parallel prompts use unique temporary files.
  - **CLI:** a trailing `/word` runs only if it is a registered command. `/load` and startup continue from the saved node. `/auto` uses the latest token count.
  - **Models and cost:** Claude Sonnet 4.5 is marked retired. Added Claude Haiku 5.5 with its higher price above 100K prompt tokens. Cache reads are priced at a discount. GPT-4.1 prices corrected.
  - **Decorators:** `log_errors` logs only failures, and has a `log_arguments` option.
  - **Development:** black 26.12.0 and isort 9.0.2 are pinned in pre-commit, CI and `requirements-dev.txt`. The install test ignores optional imports.
- Rewrote the README for clarity and brought the rest of the documentation in line with the code.
- Fixed the code problems found by the documentation review (follow-up to #272):
  - **Interrupts:** Ctrl+C can no longer leave tool calls without results. After `/load` or a restore from backup, Ctrl+C now reaches the worker thread. The interrupt takes effect when the tool returns to Python code; the tool call is then cancelled and its result recorded. The CLI waits for the worker and says when a tool is still running. A second Ctrl+C stops waiting, but a tool that is blocked in native code (waiting on a subprocess, for example) keeps running and can still change files; it records its cancellation only when it resumes.
  - **Tracing:** `configure_exporter()` and `setup_tracing(config=...)` now reach bots that already exist. `BOTS_ENABLE_TRACING=false` turns default tracing off. `enable_tracing=False` also stops tool spans.
  - **Callbacks:** `on_api_call_start`, `on_api_call_error` and the `on_step_*` callbacks now fire. Parallel functional prompts keep the bot's callbacks; they can be called from several threads at once. `on_api_call_complete` metadata includes `metrics`.
  - **Metrics:** response time and message-building time are recorded. Bots have a `bot_id` attribute (default `None`) that is passed to every metric and saved with the bot. Recording with `per_bot_only=True` does not add to the global totals again. `bot.last_metrics` holds the numbers of that bot's last call. It is one value per bot, not per thread: if two threads use the same bot, the later call overwrites the earlier one.
  - **Cost:** OpenAI and Gemini price cached tokens at the cache rate. Gemini thinking tokens count as output.
  - **Save:** every type of module global follows one rule. If it cannot be saved and a tool reads it, `save()` raises `ValueError`; otherwise it is left out.
  - **Tools:** a file passed to `add_tools` tags only its own top-level functions with its context.
  - **Functional prompts:** stop conditions such as `five_iterations` start fresh in each loop.
  - **CLI:** `/broadcast_fp` runs the chosen pattern on the selected leaves and lists failures. `/models` shows its stars correctly. `/load` says where the conversation resumed, and labels above the saved node survive a load. `--help` names `python -m bots.dev`.
  - **Decorators:** `@toolify` converts string arguments for unions such as `int | float`.
  - **Packaging:** `GeminiBot` is exported from `bots`. The `[dev]` extra matches `requirements-dev.txt`.
  - **Behaviour changes to adapt to:**
    - `par_branch` and `par_branch_while` return response nodes, like `branch`, instead of prompt nodes.
    - `bots` metrics no longer install the global OpenTelemetry `MeterProvider`. Use `configure_metrics(reader=...)` to change the metrics reader. `reset_metrics()` shuts down only the library's own provider.
    - Exporter values other than `console`, `otlp` and `none` (for example `jaeger` or `prometheus`) log a warning and export nothing.
    - The Google cache discount is 90% (cached tokens cost 10% of the input price), not 75%.
    - Auto-stash includes untracked files (`git stash push -u`).
    - `/load_stash` renames an existing untracked file that differs from the stashed copy to `<name>.before-stash`, so git can restore the stashed copy. This covers only untracked files in the stash. A conflict in a tracked file can still make the apply fail. A file whose bytes match the stashed copy is removed without a backup, even if its permissions differ.
- Fixed four open bugs:
  - **Metrics display:** the CLI shows the metrics of each API call once, read from the bot's own `last_metrics`. Before, it read a shared slot that every reader cleared, so it could show the previous message's numbers or none, and `/auto` skipped the first response (#205).
  - **Backups of long conversations:** copying a bot (`bot * 1`, `copy.deepcopy`, the CLI backup) no longer hits the recursion limit on long conversations. Before, such a backup could quietly share the live conversation instead of copying it. If a copy fails, the bot keeps its callbacks and API key (#226).
  - **Branching from a tool call:** a new message sent from an assistant node that called tools (after `/up`, `/left` or `/right`) now carries that node's tool results, so Anthropic no longer rejects it with `tool_use` ids without `tool_result` blocks (#253).
  - **`repair_mojibake`:** repairs any UTF-8 text that was decoded as cp1252 or latin-1, including text garbled more than once, and leaves valid accented, CJK and emoji text alone. Files keep their CRLF line endings. The `repair-mojibake` pre-commit hook skips files that hold mojibake on purpose (encoding tests and docs) (#268).
- **Behaviour change:** the `subagent` tool now starts a fresh agent (same class, model, settings, tools and API key) with an empty conversation, instead of a copy of the calling bot. The subagent no longer sees the caller's conversation, so each task must carry its own context, and its work is no longer grafted into the caller's tree; only its final response comes back as the tool result. Use `branch_self` for work that needs the current conversation. Subagents nest at most two levels deep (`MAX_SUBAGENT_DEPTH`), and the first task tells the subagent to do the work itself, so a model can no longer hand the same task on without end (#266).
- Added `bots/flows/batch.py`, which sends prompts through Anthropic's Message Batches API at half the normal price. `batch_branch` is `par_branch` through a batch. `submit_batch` returns a `BatchJob` that can be saved, loaded in another process, waited on and cancelled. A request can carry a `cache_prefix`, shared text with a 1-hour cache breakpoint. `AnthropicMailbox.build_request` now builds the request body for both direct and batch calls.
- **Cost:** `calculate_cost` takes `cache_creation_1h_tokens`, because 1-hour cache writes cost 2x the input price, not 1.25x. Cache reads on Claude Opus and Sonnet 5.5 and 5.6 are priced at 5% of the input price, and on Fable and Mythos 5.1 and 5.2 at 2.5%. All were priced at 10% before, so the reported cost was too high.

## [3.0.0] - 2025-10-03

### Major Release - 248 commits since v2.0.0

This is a significant release representing months of development, testing, and refinement.

### Highlights

- **Multi-Provider Support**: Full support for Anthropic Claude, OpenAI GPT, and Google Gemini
- **Enhanced Testing**: Comprehensive test suite with 97%+ pass rate across all providers
- **CLI Improvements**: Updated CLI with latest models and improved functional prompts
- **Tool Ecosystem**: Expanded tool library including web search, python_edit, and self-tools
- **CI/CD Stability**: Fixed encoding issues, improved workflow reliability

### Added (25+ new features)

- Google Gemini API integration
- MockBot testing infrastructure
- Web search tool with structured output
- Enhanced python_edit tool with comprehensive documentation
- Branch_self tool for parallel conversation exploration
- Functional prompts system (par_branch, par_branch_while, etc.)
- Tutorial and getting started guides

### Fixed (71+ bug fixes)

- CI/CD pipeline encoding (BOM) issues
- Test reliability across all providers
- Tool execution and result integration
- Function calling formats for all APIs
- Save/load functionality for all bot types
- Infinite loop prevention in tool calls
- CLI parameter handling and error messages

### Improved (24+ updates)

- Test coverage and stability
- Error handling and reporting
- Code formatting (Black 25.9.0)
- Documentation and guides
- Model support (Claude 4.5 Sonnet, GPT-4, Gemini 2.5)

### Technical Details

- 248 commits since v2.0.0
- Upgraded to Black 25.9.0 for code formatting
- Fixed actionlint workflow configuration
- Added comprehensive test matrix for all providers
- Improved tool serialization and deserialization

## [2.0.0] - Previous Release

Initial tagged release.
