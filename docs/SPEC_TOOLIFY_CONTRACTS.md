# Contract Checks for `@toolify`

## Overview

`@toolify` (in `bots/dev/decorators.py`) can check a tool call before the tool runs. You give it lists of contract functions. If a contract fails, the tool does not run and the model gets the reason.

Use contracts for rules a tool must not break. Examples: a Python edit must leave valid syntax, and a file operation must stay inside an allowed directory.

## Signature

```python
def toolify(description: str = None, preconditions: list = None, postconditions: list = None)
```

- `description`: replaces the function's docstring.
- `preconditions`: contracts to check before the tool runs.
- `postconditions`: contracts that are also checked before the tool runs. The name describes intent only: use it for a contract that checks whether the *result* of the operation would be valid. Nothing is checked after the tool runs.

`@toolify()` and `@toolify("description")` work as before. Without contracts there are no checks.

## Contract Functions

A contract takes the same arguments as the tool and returns `(is_valid, error_message)`:

```python
def title_not_empty(title: str, content: str) -> tuple[bool, str]:
    if not title.strip():
        return False, "Title cannot be empty"
    return True, ""
```

- A contract gets the arguments after `@toolify` has converted them to the hinted types. For a parameter hinted with several types, such as `int | str`, a string is tried against the members in this order: bool (only the words `"true"` and `"false"`, in any case and with surrounding spaces ignored), int, float, the other members, and str last. So `"5"` becomes `5`, `" false "` becomes `False`, and `"five"` stays a string. A member of a `str`-based `Enum` counts as a conversion: for `Mode | int`, `"read"` becomes `Mode.READ`. If no member accepts the value, it stays a string. A contract that assumes a number then raises, and the tool does not run. Check the type in the contract when a union includes `str`.
- A contract can read state. It must not change state.
- A contract can raise an exception. That also stops the tool.

## What Happens on a Call

1. Convert string arguments to the types in the tool's type hints.
2. Run every precondition. If any return `False`, return the failure message and stop.
3. Run every postcondition. If any return `False`, return the failure message and stop.
4. Run the tool and convert its result to a string.

Preconditions and postconditions are reported separately: if a precondition fails, the postconditions are not run.

### Failure message

All failed contracts of the same kind are listed together:

```
Contract validation failed:
Preconditions:
  - Title cannot be empty
```

```
Contract validation failed:
Postconditions:
  - Invalid markdown: Missing closing bracket on line 5
```

If a contract raises, the checks stop at once and the result is the standard tool error: `Tool Failed: <message>` followed by a traceback (`_process_error` in `bots/utils/helpers.py`). Failures from other contracts are not included.

A contract message that comes from a `False` return does not start with `Tool Failed:`, so `@log_errors` does not log it.

## Example

```python
from bots.dev.decorators import toolify


def title_not_empty(title: str, content: str) -> tuple[bool, str]:
    if not title.strip():
        return False, "Title cannot be empty"
    return True, ""


def content_is_valid_markdown(title: str, content: str) -> tuple[bool, str]:
    issues = check_markdown(content)
    if issues:
        return False, f"Invalid markdown: {issues}"
    return True, ""


@toolify(
    description="Create a new note with the given title and content.",
    preconditions=[title_not_empty],
    postconditions=[content_is_valid_markdown],
)
def create_note(title: str, content: str) -> str:
    return f"Created note: {title}"
```

## Not Implemented

- Checks after the tool runs, with rollback.
- Contracts that depend on other contracts.
- Metrics for contract failures.

## Related

- [TOOLIFY_TRUNCATION.md](TOOLIFY_TRUNCATION.md): truncation of long tool output.
- [tool_handling.md](tool_handling.md): how tools are registered, run and saved.
