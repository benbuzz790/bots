# Bot Callbacks System

## Overview

The bots framework provides a flexible callback system for monitoring and responding to bot operations in real-time. Callbacks enable:

- **Progress indicators** for CLI applications
- **Custom logging** and monitoring
- **Integration with observability systems** (OpenTelemetry)
- **Event-driven workflows** and automation
- **User experience enhancements** with real-time feedback

Callbacks are invoked at key points during bot operations, allowing you to hook into the bot's lifecycle without modifying its core logic.

Every bot class (`AnthropicBot`, `ChatGPT_Bot`, `GeminiBot`) takes a `callbacks` argument. You can also assign `bot.callbacks` later.

## Table of Contents

1. [Quick Start](#quick-start)
2. [Callback Interface](#callback-interface)
3. [Built-in Implementations](#built-in-implementations)
4. [Custom Callbacks](#custom-callbacks)
5. [Integration Patterns](#integration-patterns)
6. [Best Practices](#best-practices)
7. [Examples](#examples)

---

## Quick Start

### Using Progress Callbacks

```python
from bots import AnthropicBot
from bots.observability.callbacks import ProgressCallbacks

# Simple progress dots
bot = AnthropicBot(callbacks=ProgressCallbacks())
response = bot.respond("Analyze this codebase")
# Output: ........

# Verbose progress with tool names
bot = AnthropicBot(callbacks=ProgressCallbacks(verbose=True))
response = bot.respond("Analyze this codebase")
# Output: [Responding ✓ → view_dir ✓ ✓]
```

### Using OpenTelemetry Callbacks

```python
from bots import AnthropicBot
from bots.observability.callbacks import OpenTelemetryCallbacks

# Automatic integration with OpenTelemetry tracing
bot = AnthropicBot(callbacks=OpenTelemetryCallbacks())
response = bot.respond("Hello!")
# Events are added to the bot's OpenTelemetry spans
```

---

## Callback Interface

### BotCallbacks Base Class

All callback implementations inherit from `BotCallbacks`, a base class that defines 12 callback methods. **All methods are optional** - the defaults do nothing, so you only implement the ones you care about.

The framework calls all twelve methods. See [Callback Lifecycle](#callback-lifecycle).

```python
from bots.observability.callbacks import BotCallbacks
from typing import Optional, Dict, Any

class BotCallbacks(ABC):
    """Abstract base class for bot operation callbacks."""

    # Respond lifecycle
    def on_respond_start(self, prompt: str, metadata: Optional[Dict[str, Any]] = None) -> None:
        """Called when bot.respond() starts."""
        pass

    def on_respond_complete(self, response: str, metadata: Optional[Dict[str, Any]] = None) -> None:
        """Called when bot.respond() completes successfully."""
        pass

    def on_respond_error(self, error: Exception, metadata: Optional[Dict[str, Any]] = None) -> None:
        """Called when bot.respond() encounters an error."""
        pass

    # API call lifecycle
    def on_api_call_start(self, metadata: Optional[Dict[str, Any]] = None) -> None:
        """Called before each request to the model."""
        pass

    def on_api_call_complete(self, metadata: Optional[Dict[str, Any]] = None) -> None:
        """Called after each model response, before its tool calls run."""
        pass

    def on_api_call_error(self, error: Exception, metadata: Optional[Dict[str, Any]] = None) -> None:
        """Called when a request to the model raises an exception."""
        pass

    # Tool execution lifecycle
    def on_tool_start(self, tool_name: str, metadata: Optional[Dict[str, Any]] = None) -> None:
        """Called when a tool execution starts."""
        pass

    def on_tool_complete(self, tool_name: str, result: Any, metadata: Optional[Dict[str, Any]] = None) -> None:
        """Called when a tool execution completes successfully."""
        pass

    def on_tool_error(self, tool_name: str, error: Exception, metadata: Optional[Dict[str, Any]] = None) -> None:
        """Called when a tool execution encounters an error."""
        pass

    # Processing step lifecycle
    def on_step_start(self, step_name: str, metadata: Optional[Dict[str, Any]] = None) -> None:
        """Called when a step starts: "build_messages", "process_response" or "execute_tools"."""
        pass

    def on_step_complete(self, step_name: str, metadata: Optional[Dict[str, Any]] = None) -> None:
        """Called when a step finishes."""
        pass

    def on_step_error(self, step_name: str, error: Exception, metadata: Optional[Dict[str, Any]] = None) -> None:
        """Called when a step raises an exception."""
        pass
```

### Callback Lifecycle

For `AnthropicBot`, one `bot.respond()` call invokes the callbacks in this order:

```
1.  on_respond_start(prompt)
2.  on_api_call_start()                    # before the request
3.  on_step_start("build_messages")        # the conversation becomes provider messages
    on_step_complete("build_messages")
                                           # the request runs; on_api_call_error(error) if it raises
4.  on_step_start("process_response")      # the reply is read
    on_step_complete("process_response")
5.  on_api_call_complete()                 # the model has replied; tools have not run yet
6.  on_step_start("execute_tools")         # only if the reply has tool calls
7.  on_tool_start(tool_name)               # for each tool call in the reply
8.  on_tool_complete(tool_name, result)    # or on_tool_error(tool_name, error)
9.  on_step_complete("execute_tools")
10. on_respond_complete(response)          # or on_respond_error(error)
```

A step that raises an exception reports `on_step_error(step_name, error)` instead of `on_step_complete`.

For `AnthropicBot`, `respond()` makes one API call and runs the tools that the reply asks for. It does not send the tool results back; the next `respond()` call does. Flows such as `fp.chain` or `fp.prompt_while` call `respond()` repeatedly, so the sequence repeats for each call.

An API error is reported twice: first through `on_api_call_error`, then through `on_respond_error` when `respond()` fails.

#### `ChatGPT_Bot` and `GeminiBot`

These bots send tool results back themselves, so one `respond()` can make several requests. The order differs from the list above:

```
1.  on_respond_start(prompt)
2.  on_api_call_start()                    # first request
3.  on_step_start("build_messages") / on_step_complete("build_messages")
4.  on_step_start("process_response")      # tool rounds run inside this step
      on_tool_start(tool_name)             # for each tool call in this round
      on_tool_complete(tool_name, result)  # or on_tool_error(tool_name, error)
      on_api_call_start()                  # follow-up request with the tool results
      ...                                  # repeats until a reply has no tool calls
    on_step_complete("process_response")
5.  on_api_call_complete()                 # once, after the final reply
6.  on_respond_complete(response)          # or on_respond_error(error)
```

- Each request reports `on_api_call_start`, and `on_api_call_error` if it fails.
- `on_api_call_complete` fires once per `respond()`, not once per request.
- Tool rounds report no `execute_tools` step. That step appears only if the bot stops at its tool-round limit, which leaves the last reply's tool calls for `respond()` to run.

### Metadata Dictionary

Each callback receives a `metadata` dictionary:

| Callback | Metadata keys |
|----------|---------------|
| `on_respond_start` | `bot_name`, `model` (model ID string) |
| `on_respond_complete` | `bot_name` |
| `on_respond_error` | `bot_name`, `prompt` |
| `on_api_call_start` | `bot_name`, `provider`, `model` |
| `on_api_call_error` | `bot_name`, `provider`, `model` |
| `on_api_call_complete` | `bot_response` (the reply text), `tool_count` (number of tool calls in the reply) |
| `on_step_start` | `tool_count` for `execute_tools`; empty for the other steps |
| `on_step_complete` | `duration` (seconds), plus the keys from `on_step_start` |
| `on_step_error` | `duration` (seconds), plus the keys from `on_step_start` |
| `on_tool_start` | `request` (the provider's tool-call block), `tool_args` (the arguments as a dict) |
| `on_tool_complete` | `duration` (seconds) |
| `on_tool_error` | `duration` (seconds) |

Token counts and cost are in the `on_api_call_complete` metadata, under `metrics`:

```python
def on_api_call_complete(self, metadata=None):
    usage = (metadata or {}).get('metrics', {})
    # {'input_tokens': ..., 'output_tokens': ..., 'cached_tokens': ..., 'cost': ..., 'duration': ...}
```

These are the numbers of the API call that just finished, for this bot only. The same dict is available as `bot.last_metrics`. Use them in callbacks: they stay correct when several bots run at the same time.

For `ChatGPT_Bot` and `GeminiBot`, `metrics` covers only the final request of a `respond()`. The earlier requests in a tool exchange are not in it, so a cost total built from `on_api_call_complete` is too low. For complete accounting, use the session totals (`metrics.get_total_cost(since_timestamp)`, `metrics.get_total_tokens(since_timestamp)`) or the per-bot totals (`metrics.get_bot_cost(bot_id)`, `metrics.get_bot_tokens(bot_id)`); see [Per-Bot Tracking](../observability_per_bot_tracking.md).

`metrics.get_and_clear_last_metrics()` also returns the last recorded values, but from one slot shared by every bot in the process, and reading clears it. With concurrent bots it can return another bot's numbers. Use it only where a single bot runs. See [COST_TRACKING.md](COST_TRACKING.md) and [Per-Bot Tracking](../observability_per_bot_tracking.md).

### Errors in Callbacks

An exception raised inside a callback does not stop the bot. Exceptions from the respond, API-call and step callbacks are logged as warnings; exceptions from the tool callbacks are ignored silently. `KeyboardInterrupt` is the exception to this: it passes through, and the bot still stores a result for every pending tool call before it re-raises.

### Callbacks and Saved Bots

Callbacks are not written to `.bot` files. A loaded bot has `callbacks=None`; assign them again after `load`.

Copies made with `bot * n` or `copy.deepcopy(bot)` share the original bot's callbacks object.

The parallel flows (`fp.par_branch`, `fp.par_branch_while`, `fp.broadcast_to_leaves`, `fp.broadcast_fp`) run each branch on a copy of the bot that they load from a temporary save file. Each copy gets the original bot's callbacks object (and its `bot_id`), so callbacks are called inside parallel branches. The branches run in threads: **one callbacks object receives calls from several threads at the same time**, and the events of different branches interleave. A callback class that keeps state must be thread-safe. `fp.par_dispatch` runs on the bots you pass it, each with its own callbacks.

---

## Built-in Implementations

### 1. ProgressCallbacks

Displays progress indicators in the CLI for user feedback.

**Features:**

- Simple dots (`.`) or verbose output with tool names
- Real-time feedback during long operations
- Configurable output stream
- Minimal performance overhead

**Usage:**

```python
from bots.observability.callbacks import ProgressCallbacks

# Simple mode (just dots)
callbacks = ProgressCallbacks(verbose=False)

# Verbose mode (step names)
callbacks = ProgressCallbacks(verbose=True)

# Custom output stream
import sys
callbacks = ProgressCallbacks(verbose=True, file=sys.stderr)

# Use with bot
bot = AnthropicBot(callbacks=callbacks)
```

**Output Examples:**

```
# Simple mode
........

# Verbose mode (a reply that calls view_file and python_edit)
[Responding ✓ → view_file ✓ → python_edit ✓ ✓]
```

### 2. OpenTelemetryCallbacks

Integrates with OpenTelemetry tracing for comprehensive observability.

**Features:**

- Adds events to the current OpenTelemetry span
- Records exceptions from `on_respond_error`
- Does nothing if OpenTelemetry is not available or no span is recording

**Usage:**

```python
from bots.observability.callbacks import OpenTelemetryCallbacks

# Basic usage
callbacks = OpenTelemetryCallbacks()
bot = AnthropicBot(callbacks=callbacks)

response = bot.respond("Hello!")
# Events are added to the current span
```

**Events recorded in normal operation:**

- `respond.start` / `respond.complete`
- `api_call.start` / `api_call.complete` / `api_call.error`
- `step.{name}.start` / `step.{name}.complete` / `step.{name}.error`, where the name is `build_messages`, `process_response` or `execute_tools`
- `tool.start` / `tool.complete` / `tool.error`

**Attributes:**

- Each event carries the callback's metadata as event attributes, plus `prompt.length`, `response.length` or `tool.name`.
- `on_api_call_complete` copies `input_tokens`, `output_tokens` and `cost_usd` to span attributes (`api.input_tokens`, ...) when the metadata contains them. The framework's metadata does not, so these attributes are set only when you call the callback yourself.

The spans already carry token counts without this class; see the span table in [SETUP.md](SETUP.md#what-is-recorded). `OpenTelemetryCallbacks` adds events to those spans. It does not create spans or export anything on its own.

---

## Custom Callbacks

### Basic Custom Callback

Implement only the methods you need:

```python
from bots.observability.callbacks import BotCallbacks

class LoggingCallbacks(BotCallbacks):
    """Simple logging callback."""

    def on_respond_start(self, prompt, metadata=None):
        print(f"[LOG] Starting response to: {prompt[:50]}...")

    def on_respond_complete(self, response, metadata=None):
        print(f"[LOG] Response complete: {len(response)} characters")

    def on_tool_start(self, tool_name, metadata=None):
        print(f"[LOG] Executing tool: {tool_name}")

# Use it
bot = AnthropicBot(callbacks=LoggingCallbacks())
```

### Advanced Custom Callback

Track metrics and send to external system:

```python
from bots.observability.callbacks import BotCallbacks
import time
import requests

class MetricsCallbacks(BotCallbacks):
    """Send metrics to external monitoring system."""

    def __init__(self, metrics_endpoint):
        self.metrics_endpoint = metrics_endpoint
        self.start_time = None

    def on_respond_start(self, prompt, metadata=None):
        self.start_time = time.time()

    def on_respond_complete(self, response, metadata=None):
        duration = time.time() - self.start_time

        # Send metrics to external system
        requests.post(self.metrics_endpoint, json={
            'event': 'bot_respond',
            'duration': duration,
            'response_length': len(response),
            'bot_name': (metadata or {}).get('bot_name'),
            'timestamp': time.time()
        })

    def on_api_call_complete(self, metadata=None):
        # Cost and tokens of this call, for this bot only
        last = (metadata or {}).get('metrics', {'cost': 0.0, 'input_tokens': 0, 'output_tokens': 0})
        requests.post(self.metrics_endpoint, json={
            'event': 'api_cost',
            'cost_usd': last['cost'],
            'input_tokens': last['input_tokens'],
            'output_tokens': last['output_tokens'],
            'timestamp': time.time()
        })

# Use it
callbacks = MetricsCallbacks('https://metrics.example.com/api')
bot = AnthropicBot(callbacks=callbacks)
```

### Combining Multiple Callbacks

Use a composite pattern to combine multiple callback implementations:

```python
from bots.observability.callbacks import BotCallbacks
from typing import List

class CompositeCallbacks(BotCallbacks):
    """Combine multiple callback implementations."""

    def __init__(self, callbacks: List[BotCallbacks]):
        self.callbacks = callbacks

    def on_respond_start(self, prompt, metadata=None):
        for cb in self.callbacks:
            try:
                cb.on_respond_start(prompt, metadata)
            except Exception as e:
                print(f"Callback error: {e}")

    def on_respond_complete(self, response, metadata=None):
        for cb in self.callbacks:
            try:
                cb.on_respond_complete(response, metadata)
            except Exception as e:
                print(f"Callback error: {e}")

    def on_respond_error(self, error, metadata=None):
        for cb in self.callbacks:
            try:
                cb.on_respond_error(error, metadata)
            except Exception as e:
                print(f"Callback error: {e}")

    def on_api_call_complete(self, metadata=None):
        for cb in self.callbacks:
            try:
                cb.on_api_call_complete(metadata)
            except Exception as e:
                print(f"Callback error: {e}")

    # A method that is not forwarded here is inherited from BotCallbacks and does
    # nothing, so forward every event that one of the combined callbacks handles
    # (the tool events too, in the same way).

# Use it
from bots.observability.callbacks import ProgressCallbacks, OpenTelemetryCallbacks

callbacks = CompositeCallbacks([
    ProgressCallbacks(verbose=True),
    OpenTelemetryCallbacks(),
    MetricsCallbacks('https://metrics.example.com/api')
])

bot = AnthropicBot(callbacks=callbacks)
```

---

## Integration Patterns

### 1. CLI Integration

Use `ProgressCallbacks` for interactive CLI applications:

```python
from bots import AnthropicBot, code_tools
from bots.observability.callbacks import ProgressCallbacks
import sys

def main():
    # Verbose progress for user feedback
    callbacks = ProgressCallbacks(verbose=True, file=sys.stdout)
    bot = AnthropicBot(callbacks=callbacks)
    bot.add_tools(code_tools)

    print("Bot ready! Type 'quit' to exit.")
    while True:
        prompt = input("\nYou: ")
        if prompt.lower() == 'quit':
            break

        print("Bot: ", end="", flush=True)
        response = bot.respond(prompt)
        print(f"\n{response}")

if __name__ == "__main__":
    main()
```

### 2. Functional Prompts Integration

Callbacks work seamlessly with functional prompts:

```python
from bots import AnthropicBot, code_tools
from bots.flows import functional_prompts as fp
from bots.observability.callbacks import ProgressCallbacks

# Create bot with callbacks
bot = AnthropicBot(callbacks=ProgressCallbacks(verbose=True))
bot.add_tools(code_tools)

# Use with functional prompts
responses, nodes = fp.chain(bot, [
    "Read the README.md file",
    "Summarize the key features",
    "Create a quick start guide"
])
# Progress shown for each respond() call
```

### 3. Parallel Operations

Callbacks are called inside the parallel flows. `par_branch` and `par_branch_while` run each branch on a copy of the bot, and each copy reports to the original bot's callbacks object:

```python
from bots import AnthropicBot
from bots.flows import functional_prompts as fp
from bots.observability.callbacks import ProgressCallbacks

bot = AnthropicBot(callbacks=ProgressCallbacks(verbose=True))

# Progress output from all three branches, interleaved
analyses, nodes = fp.par_branch(bot, [
    "Security analysis",
    "Performance analysis",
    "Code quality analysis"
])
```

The branches run in threads, so their output interleaves and the callbacks object is called from several threads at once. If you need the output of each branch in order, use the sequential `fp.branch`.

### 4. Production Monitoring

Combine OpenTelemetry callbacks with custom metrics:

```python
from bots import AnthropicBot
from bots.observability.callbacks import OpenTelemetryCallbacks
from bots.observability.callbacks import BotCallbacks
import logging

class ProductionCallbacks(BotCallbacks):
    """Production-ready callbacks with logging and alerting."""

    def __init__(self):
        self.logger = logging.getLogger('bot.production')
        self.error_count = 0

    def on_respond_error(self, error, metadata=None):
        self.error_count += 1
        self.logger.error(f"Bot error: {error}", extra=metadata)

        # Alert if too many errors
        if self.error_count > 10:
            self._send_alert("High error rate detected")

    def on_api_call_complete(self, metadata=None):
        # Monitor costs: the cost of this call, for this bot only
        cost = (metadata or {}).get('metrics', {}).get('cost', 0.0)
        if cost > 1.0:
            self.logger.warning(f"High cost API call: ${cost:.2f}")

    def _send_alert(self, message):
        # Send to alerting system (PagerDuty, Slack, etc.)
        pass

# Use composite callbacks for production
# (CompositeCallbacks is the class defined in "Combining Multiple Callbacks" above;
#  it is not part of bots.observability)

callbacks = CompositeCallbacks([
    OpenTelemetryCallbacks(),
    ProductionCallbacks()
])

bot = AnthropicBot(callbacks=callbacks)
```

---

## Best Practices

### 1. Error Handling

The bot catches exceptions from callbacks (see [Errors in Callbacks](#errors-in-callbacks)), but tool-callback errors are dropped without a log line. Handle and log exceptions yourself so that failures are visible:

```python
class SafeCallbacks(BotCallbacks):
    def on_respond_start(self, prompt, metadata=None):
        try:
            # Your callback logic
            self._do_something(prompt)
        except Exception as e:
            # Log but don't raise
            print(f"Callback error: {e}")
```

### 2. Performance

Keep callbacks lightweight to avoid slowing down bot operations:

```python
class FastCallbacks(BotCallbacks):
    def on_tool_complete(self, tool_name, result, metadata=None):
        # ✅ Good: Quick operation
        self.tool_count += 1

        # ❌ Bad: Slow operation
        # self._upload_to_database(result)  # Blocks bot

        # ✅ Better: Async operation
        self.queue.put((tool_name, result))  # Non-blocking
```

### 3. Graceful Degradation

Make callbacks optional and handle missing dependencies:

```python
class OptionalCallbacks(BotCallbacks):
    def __init__(self):
        try:
            import some_optional_library
            self.library = some_optional_library
            self.enabled = True
        except ImportError:
            self.enabled = False

    def on_respond_complete(self, response, metadata=None):
        if self.enabled:
            self.library.do_something(response)
```

### 4. Metadata Usage

Check that a key is present before you use it. The keys differ per callback (see [Metadata Dictionary](#metadata-dictionary)):

```python
class SmartCallbacks(BotCallbacks):
    def on_api_call_complete(self, metadata=None):
        if not metadata:
            return

        # Show the reply before its tools run
        if metadata.get('tool_count', 0) > 0:
            print(f"{metadata.get('bot_response', '')}\n(running {metadata['tool_count']} tools)")
```

### 5. Testing

Test callbacks independently from bots:

```python
def test_logging_callbacks(capsys):
    callbacks = LoggingCallbacks()

    # Test respond lifecycle
    callbacks.on_respond_start("test prompt", {"bot_name": "test"})
    callbacks.on_respond_complete("test response", {"bot_name": "test"})

    # Verify behavior
    assert capsys.readouterr().out.count("[LOG]") == 2
```

---

## Examples

### Example 1: Cost Tracking Callback

Track and alert on API costs. With `ChatGPT_Bot` or `GeminiBot`, this misses the earlier requests of a tool exchange (see [Metadata Dictionary](#metadata-dictionary)); use the session or per-bot totals for exact figures.

```python
from bots.observability.callbacks import BotCallbacks

class CostTrackingCallbacks(BotCallbacks):
    """Track API costs and alert on thresholds."""

    def __init__(self, daily_budget_usd=10.0):
        self.daily_budget = daily_budget_usd
        self.daily_cost = 0.0
        self.total_cost = 0.0

    def on_api_call_complete(self, metadata=None):
        # The cost of the call that just finished, for this bot only
        cost = (metadata or {}).get('metrics', {}).get('cost', 0.0)
        self.daily_cost += cost
        self.total_cost += cost

        # Alert if over budget
        if self.daily_cost > self.daily_budget:
            print(f"⚠️  Daily budget exceeded: ${self.daily_cost:.4f}")

        # Log high-cost calls
        if cost > 0.10:
            print(f"💰 High cost call: ${cost:.4f}")

    def reset_daily(self):
        """Call this at midnight to reset daily tracking."""
        self.daily_cost = 0.0

# Use it
callbacks = CostTrackingCallbacks(daily_budget_usd=5.0)
bot = AnthropicBot(callbacks=callbacks)
```

### Example 2: Performance Monitoring Callback

Monitor response times and tool usage:

```python
from bots.observability.callbacks import BotCallbacks
import time

class PerformanceCallbacks(BotCallbacks):
    """Monitor performance metrics."""

    def __init__(self):
        self.start_times = {}
        self.metrics = {
            'respond_times': [],
            'api_times': [],
            'tool_times': {}
        }

    def on_respond_start(self, prompt, metadata=None):
        self.start_times['respond'] = time.time()

    def on_respond_complete(self, response, metadata=None):
        duration = time.time() - self.start_times['respond']
        self.metrics['respond_times'].append(duration)

        if duration > 10.0:
            print(f"⚠️  Slow response: {duration:.2f}s")

    def on_api_call_start(self, metadata=None):
        self.start_times['api'] = time.time()

    def on_api_call_complete(self, metadata=None):
        duration = time.time() - self.start_times['api']
        self.metrics['api_times'].append(duration)

    def on_tool_start(self, tool_name, metadata=None):
        self.start_times[f'tool_{tool_name}'] = time.time()

    def on_tool_complete(self, tool_name, result, metadata=None):
        key = f'tool_{tool_name}'
        duration = time.time() - self.start_times[key]

        if tool_name not in self.metrics['tool_times']:
            self.metrics['tool_times'][tool_name] = []
        self.metrics['tool_times'][tool_name].append(duration)

    def get_summary(self):
        """Get performance summary."""
        import statistics

        return {
            'avg_respond_time': statistics.mean(self.metrics['respond_times']) if self.metrics['respond_times'] else 0,
            'avg_api_time': statistics.mean(self.metrics['api_times']) if self.metrics['api_times'] else 0,
            'slowest_tool': max(
                ((name, max(times)) for name, times in self.metrics['tool_times'].items()),
                key=lambda x: x[1],
                default=('none', 0)
            )
        }

# Use it
callbacks = PerformanceCallbacks()
bot = AnthropicBot(callbacks=callbacks)

# ... use bot ...

# Get summary
summary = callbacks.get_summary()
print(f"Average response time: {summary['avg_respond_time']:.2f}s")
print(f"Slowest tool: {summary['slowest_tool'][0]} ({summary['slowest_tool'][1]:.2f}s)")
```

### Example 3: Audit Trail Callback

Create detailed audit logs for compliance:

```python
from bots.observability.callbacks import BotCallbacks
import json
import datetime

class AuditCallbacks(BotCallbacks):
    """Create detailed audit trail."""

    def __init__(self, audit_file='audit.jsonl'):
        self.audit_file = audit_file
        self.session_id = datetime.datetime.now().isoformat()

    def _write_audit(self, event_type, data):
        """Write audit entry."""
        entry = {
            'timestamp': datetime.datetime.now().isoformat(),
            'session_id': self.session_id,
            'event_type': event_type,
            'data': data
        }

        with open(self.audit_file, 'a') as f:
            f.write(json.dumps(entry) + '\n')

    def on_respond_start(self, prompt, metadata=None):
        self._write_audit('respond_start', {
            'prompt': prompt,
            'bot_name': metadata.get('bot_name') if metadata else None
        })

    def on_respond_complete(self, response, metadata=None):
        self._write_audit('respond_complete', {
            'response_length': len(response),
            'bot_name': metadata.get('bot_name') if metadata else None
        })

    def on_tool_start(self, tool_name, metadata=None):
        self._write_audit('tool_execution', {
            'tool_name': tool_name,
            'args': metadata.get('tool_args') if metadata else None
        })

    def on_api_call_complete(self, metadata=None):
        last = (metadata or {}).get('metrics', {})
        self._write_audit('api_call', {
            'tool_count': metadata.get('tool_count') if metadata else None,
            'input_tokens': last.get('input_tokens', 0),
            'output_tokens': last.get('output_tokens', 0),
            'cost_usd': last.get('cost', 0)
        })

# Use it
callbacks = AuditCallbacks(audit_file='bot_audit.jsonl')
bot = AnthropicBot(callbacks=callbacks)
```

---

## Summary

The callback system provides a powerful, flexible way to monitor and respond to bot operations:

- **12 callback methods**, all called by the framework (respond, API-call, step and tool events)
- **All methods optional** - implement only what you need
- **Built-in implementations** for common use cases (progress, OpenTelemetry)
- **Easy to extend** with custom callbacks
- **Composable** - combine multiple callbacks
- **Safe** - an exception in a callback does not stop the bot

Use callbacks to enhance user experience, monitor performance, track costs, and integrate with external systems - all without modifying bot core logic.

---

## See Also

- [SETUP.md](SETUP.md) - OpenTelemetry setup and configuration
- [COST_TRACKING.md](COST_TRACKING.md) - Cost tracking and optimization
- [DASHBOARDS.md](DASHBOARDS.md) - Metrics visualization and dashboards
