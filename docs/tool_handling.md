# Tool Handling

## Overview

A bot uses Python functions as tools. The `ToolHandler` class in `bots/foundation/base.py` does four jobs:

1. It registers functions and writes the schema the model sees.
2. It runs the tool calls the model requests and records one result per call.
3. It keeps the source code and module state of each tool, so a bot can be saved, loaded and copied with its tools.
4. It turns tool errors into results the model can read.

Each provider has its own subclass (`AnthropicToolHandler`, `OpenAIToolHandler`, `GeminiToolHandler`) that supplies the schema formats. Everything in this document is in the shared base class.

## Core Components

### ToolHandler

The handler holds this state:

| Attribute | Contents |
|---|---|
| `tools` | The schemas sent to the model |
| `function_map` | Tool name to callable, for the tools that are loaded |
| `modules` | File path to `ModuleContext`, for every module a tool came from |
| `tool_registry` | Tools registered with `add_tools(..., lazy=True)`, loaded or not |
| `requests`, `results` | The tool calls and results of the current turn |

### ModuleContext

```python
@dataclass
class ModuleContext:
    name: str             # Module name
    source: str           # Complete source code
    file_path: str        # Real file path, or a generated path for dynamic modules
    namespace: ModuleType # The module object the source was executed in
    code_hash: str        # Hash of the source
```

A save writes `source`, and a load executes it again to rebuild the functions. `namespace` holds the module's live globals. `code_hash` is checked on load: a module whose source does not match its hash is skipped.

A tool function points to its module through the attribute `__module_context__`.

### Which functions get a `__module_context__` tag

The handler tags only functions that the module itself defines. A function that the module imports is not tagged.

This matters because an imported function is a shared object. If a tool module does `from bots.tools.code_tools import view`, the name `view` in that module is the same object every other part of the process uses. Tagging it would change it for everyone, and a later `add_tool(view)` would trust the wrong tag.

The check is `_defined_in(obj, namespace, name, source)`:

- If the module source has a top-level `def` or `class` with that name, and the namespace still holds that object under that name, the object is local. This also covers a local function wrapped by an imported decorator that does not set `__wrapped__`.
- Otherwise the object is local only if its `__globals__` is the module namespace (after `inspect.unwrap`), or, for objects without `__globals__`, if its `__module__` is the module's name.

`_add_tools_from_module` (source-only modules) and `from_dict` (loading) use this check. `_add_tools_from_file` takes its names from the top-level `def` statements in the file and applies the same check, so imported functions are not candidates there either. A nested `def` is ignored, also when it has the same name as an imported function.

## Adding Tools

`Bot.add_tools(*args, lazy=False)` accepts functions, file paths, modules, and lists or tuples of these. It calls one of three handler methods.

### A single function: `add_tool(func)`

1. Generate the schema.
2. If the function has no `__module_context__`:
   - A function with source: clean the source, collect the globals it needs (`_build_function_context`), capture its decorators and helper functions, execute the source in a new dynamic module, and use the function from that module. The new function is tagged with the new context.
   - A built-in: a small wrapper function is generated and handled the same way.
   - A function with no source (`inspect.getsource` fails): it is kept as it is. It is saved as a "dynamic function" (see below).
3. If the function already has a `__module_context__` (from another handler or from a loaded bot), that context is recorded in this handler's `modules` too. Without this, a save would list the tool under a module it never writes.
4. Register the schema and the function. A tool with the same name is replaced.

### A file: `_add_tools_from_file(path)`

The handler reads the file, executes it in a new module (with the file's directory on `sys.path` during execution), and adds each function that has a top-level `def` in the file and a name that does not start with an underscore. An `async def` is skipped: `exec_requests` calls tools without awaiting them, so an async tool would never run. A path that does not exist raises `FileNotFoundError`. Other failures raise `ModuleLoadError`. Catch both.

### A module: `_add_tools_from_module(module)`

If the module has a `__file__` that exists, the handler uses the file path above. If it has a `__source__` attribute instead, the handler executes that source in a new dynamic module and adds each public function that the source defines (see the `_defined_in` rule). A module with neither raises `ModuleLoadError`.

### Lazy registration

`add_tools(..., lazy=True)` calls `register_tool`, which puts the tool in `tool_registry` but not in `tools` or `function_map`. The model does not see the tool until `load_tool_by_name` loads it.

## Running Tool Calls

`exec_requests()` runs the calls in `self.requests` in order. For each call it:

1. Gets the name and arguments with `tool_name_and_input`.
2. Calls the function. If the function has a `_bot` parameter, the handler passes the bot in.
3. Records the result with `generate_response_schema`.

Errors become results, not exceptions. A missing tool, bad arguments (`TypeError`) and any other exception each produce an error result built by `generate_error_schema`, so the model can read the error and try again.

### Ctrl+C

Providers reject a conversation where a tool call has no result. So an interrupt must still leave a result for every call.

- `exec_requests` stores each result by the index of its call as soon as the tool returns. On `KeyboardInterrupt` it keeps the stored results, adds a "Cancelled by user (Ctrl+C)" error result for every other call, puts the list in `self.results`, and raises the interrupt again.
- Cancellation results are built from the call's identity only. The arguments are not parsed, so a call with malformed arguments still gets a result.
- `Bot._cvsn_respond` attaches those results to the conversation node that holds the calls, then lets the interrupt continue to the caller. This also covers an interrupt before any tool starts (for example, in a callback): every call is then cancelled without running.
- An interrupt can also arrive after the last tool returned but before the results are on the conversation. The handler keeps the per-index results in `_recorded` while it runs, and `ToolHandler.store_interrupted_results(node)` rebuilds the full list from it: finished tools keep their real results, and nothing is run twice. Each `exec_requests` run also registers its own requests and results, and recovery picks the run whose requests are the calls on `node`. So if a tool makes the bot respond again (a nested run on the same handler), an interrupt in the outer run still answers the outer calls. Storing is idempotent. All three providers store results inside the same guard, and `ToolHandler.exec_requests_for(node)` does both steps (run, then store on `node`) for code that wants them together.

Tool spans (`tools.execute_all` and one span per tool) follow the owning bot: a bot created with `enable_tracing=False` creates none.

An interrupt at any point from the moment the calls are on the node until their results are stored leaves a valid conversation, and the next `respond()` works.

When `respond` runs in a worker thread, as it does in the CLI after `/load` or a restore from backup, the CLI raises the `KeyboardInterrupt` inside that worker (`bots/utils/interrupt_handler.py`), so the same cancellation results are recorded. Python delivers it at the worker's next bytecode instruction. A tool that is blocked in a long system call, such as waiting on a subprocess, sees the interrupt only when that call returns. Until then the CLI waits and says that the tool is still running.

## Saving, Loading and Copying

### What a save contains

`ToolHandler.to_dict()` writes:

- `tools`: the schemas.
- `modules`: for each module, its name, source, absolute and relative file path, code hash, and serialized globals.
- `function_paths`: tool name to module path, or `"dynamic"` for a function with no module.
- `dynamic_functions`: the functions marked `"dynamic"`, serialized with dill.
- `tool_registry`: the registry, with a `loaded` flag for each tool.
- `requests`, `results`, and `save_cwd` (the working directory at save time).

`Bot.save()` also records the position in the conversation tree as `conversation_cursor`, a list of reply indexes from the root. `Bot.load()` goes back to that node. A file saved before this field existed has no cursor; the load then follows the last reply at each level down to a leaf.

### Module globals

`_serialize_globals` decides what to store for each global in a module namespace. Names that start with `__` are skipped.

| Global | Stored as |
|---|---|
| `int`, `float`, `str`, `bool` | The value |
| `list` or `dict` that JSON can write | The value |
| `list` or `dict` that JSON cannot write | dill, base64-encoded, with a SHA-256 hash (`__pickled_value__`) |
| Module | Its name; it is imported again on load |
| Callable with a name that starts with `_` (helper) | dill, with a hash. Helpers from dynamic modules are skipped: the source recreates them |
| Other callable (imported function, decorator, class) | dill, with a hash |
| Anything else (`None`, `tuple`, `set`, `bytes`, class instances, ...) | dill, base64-encoded, with a SHA-256 hash (`__pickled_value__`) |

One rule covers every value that goes to dill as a `__pickled_value__`. If dill cannot store it either (a lock, a generator or an open connection, for example), the result depends on whether a tool uses it:

- If no function in the module reads the global, it is left out.
- If a function in the module reads it, `save()` raises `ValueError` and names the global. Only real global reads count (including reads in nested functions): an attribute with the same name, as in `DATA.items()` next to a global `items`, is not a read. The fix is to make the value JSON- or pickle-friendly, or to build it inside the tool.

A failed dill of a callable prints a warning and the save continues: step 4 of the load recreates the functions that the source defines.

### Loading

`ToolHandler.from_dict()` rebuilds each module in this order:

1. Check the code hash. On a mismatch, print a warning and skip the module.
2. Resolve the file path (`_resolve_module_path`). The handler tries the original absolute path, the relative path from the current directory, the relative path from `save_cwd`, the file name in the current directory, and the file name in a `tools/` subdirectory. If none exists it keeps the original path; the module still loads, because it is built from the saved source. This lets a `.bot` file move between machines and directories.
3. Restore the serialized globals into a new module. Each dill value is checked against its hash first; a mismatch prints a warning and the value is skipped.
4. Execute the module source in that module. This recreates every function the source defines, so a helper that dill could not restore still exists after this step.
5. Map the tool names in `function_paths` to the new functions, and tag the ones the module defines.

Then the handler restores dynamic functions and the tool registry. At the end it compares the functions it expected with the functions it loaded and prints a warning that lists any that are missing, with the modules that failed.

### Why both source and dill

Source code is portable: it works in another process and on another machine, and a person can read it. dill is not portable in the same way, but it can carry objects that are not in the module source, such as an imported decorator or a helper defined elsewhere. The handler stores both. On load, dill failures are silent for callables because step 4 recreates everything the source defines; only a function that exists in neither place is lost, and the final check reports it. The final check compares tool names only. It does not check what a tool depends on: if dill could not restore a callable that a tool uses, the tool is still recreated from source and passes the check, and then fails when it is called.

### Dynamic functions

A function with no retrievable source and no module context is saved by `_serialize_dynamic_function`: dill first, with a hash, and metadata only (name, docstring, module, qualified name) if dill fails. A function restored from metadata is a placeholder, not a working tool.

### Copies

Bots are copied in memory by `copy.deepcopy`, by `bot * n`, and by tools such as `branch_self`. A copy does not go through JSON, so `Bot.__deepcopy__` calls `to_dict(for_persistence=True, json_safe_globals=False)`: `list` and `dict` globals are kept as they are, including ones JSON cannot write, and the copied tools can still read them. The other non-JSON values are not carried over by the copy, and a copy never raises the `ValueError` above.

`pickle` gets its state from `Bot._serialize_for_deepcopy`, through `Bot.__getstate__`. Normally that state holds the tool handler serialized with dill. Only if dill fails does it fall back to `to_dict(for_persistence=False)`, which leaves globals out completely.

## Errors

```python
class ToolHandlerError(Exception): ...      # Base class
class ToolNotFoundError(ToolHandlerError): ...  # The requested tool is not registered
class ModuleLoadError(ToolHandlerError): ...    # A file or module could not be loaded
```

`ToolNotFoundError` is caught inside `exec_requests` and becomes an error result. `ModuleLoadError` is raised to the caller of `add_tools`.

## Writing Tools

- Use module-level functions with type hints and a docstring. The docstring is the tool description.
- Return a string. `@toolify` (in `bots/dev/decorators.py`) converts the return value to a string, converts string arguments to the hinted types, and turns exceptions into a `"Tool Failed: ..."` result.
- Keep helper functions in the same module as the tool.
- Keep module-level state simple. Numbers, strings, and JSON-friendly lists and dicts save cleanly. A global that neither JSON nor dill can store stops the save if a tool reads it.
- Test a save and load cycle for any tool module with helpers, decorators or module state.

### Related decorator behaviour

- `@toolify` string conversion: for an `Optional[...]` parameter, the strings `"None"` and `"null"` become `None`, unless `str` is one of the allowed types. With `Optional[str]`, `"None"` stays a string.
- `@toolify` with a union of several types (`int | float`, `Optional[int | str]`): a string argument is tried as `bool` (only `"true"` and `"false"`), then `int`, then `float`, then the other members in the order written, with `str` last. So `"5"` for `int | str` becomes `5`, and `"five"` stays a string. If no member accepts the value, it is passed on unchanged.
- `@log_errors` writes to `error_log.txt` only when the function raises or returns a string that starts with `"Tool Failed:"`. Other output is not treated as a failure, even if it starts with `"Error:"`. The call's arguments are logged only with `@log_errors(log_arguments=True)`.
- The editing tools (`python_edit`, `markdown_edit`, `patch_edit`) remove a leading byte-order mark when they read and write. They do not strip whitespace, so indentation and the final newline are kept.
- `view` is different. It only reads. It does not remove a leading byte-order mark, and it removes trailing whitespace from each line it shows, so do not use its output to check trailing whitespace.

## Security

- Loading a `.bot` file executes the module source in it and unpickles its dill data. Load only files you trust. The hashes detect corruption, not a malicious file: someone who can edit the file can also edit the hashes.
- Tools run with the permissions of the Python process. See [Sandboxing.md](Sandboxing.md).

## Tests

| Topic | File |
|---|---|
| Helper functions survive save and load | `tests/e2e/test_specific_helper_bug.py` |
| Every way to add tools, across one and two save/load cycles | `tests/integration/test_save_load_matrix.py` |
| Step-by-step serialization trace | `tests/integration/test_save_load_debug.py` |
| Context tags on imported functions | `tests/unit/test_review_tool_context.py` |
| Ctrl+C results, decorated local tools, non-JSON globals | `tests/unit/test_review_round2_base.py` |
| The save rule for non-JSON globals of every type | `tests/unit/test_followup_save_globals.py` |
| Ctrl+C before results are stored, tool spans and `enable_tracing`, top-level names in files | `tests/unit/test_followup_batch3_tools.py` |
| Ctrl+C in a worker thread, `@toolify` unions | `tests/unit/test_followup_cli2_fixes.py` |
| Ctrl+C after a nested run, async functions in files, global reads for the save rule | `tests/unit/test_review273_base.py` |
