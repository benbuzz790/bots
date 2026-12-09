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

The framework calls seven of the twelve methods. It never calls `on_api_call_start`, `on_api_call_error` or the three `on_step_*` methods; they exist for your own code to call. See [Callback Lifecycle](#callback-lifecycle).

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
        """Not called by the framework."""
        pass

    def on_api_call_complete(self, metadata: Optional[Dict[str, Any]] = None) -> None:
        """Called after each model response, before its tool calls run."""
        pass

    def on_api_call_error(self, error: Exception, metadata: Optional[Dict[str, Any]] = None) -> None:
        """Not called by the framework."""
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
        """Not called by the framework."""
        pass

    def on_step_complete(self, step_name: str, metadata: Optional[Dict[str, Any]] = None) -> None:
        """Not called by the framework."""
        pass

    def on_step_error(self, step_name: str, error: Exception, metadata: Optional[Dict[str, Any]] = None) -> None:
        """Not called by the framework."""
        pass
```

### Callback Lifecycle

One `bot.respond()` call invokes the callbacks in this order:

```
1. on_respond_start(prompt)
2. on_api_call_complete()                 # the model has replied; tools have not run yet
3. on_tool_start(tool_name)               # for each tool call in the reply
4. on_tool_complete(tool_name, result)    # or on_tool_error(tool_name, error)
5. on_respond_complete(response)          # or on_respond_error(error)
```

`respond()` makes one API call and runs the tools that the reply asks for. It does not send the tool results back; the next `respond()` call does. Flows such as `fp.chain` or `fp.prompt_while` call `respond()` repeatedly, so the sequence repeats for each call.

API errors are reported through `on_respond_error`. There is no separate API-call error callback.

### Metadata Dictionary

Each callback receives a `metadata` dictionary:

| Callback | Metadata keys |
|----------|---------------|
| `on_respond_start` | `bot_name`, `model` (model ID string) |
| `on_respond_complete` | `bot_name` |
| `on_respond_error` | `bot_name`, `prompt` |
| `on_api_call_complete` | `bot_response` (the reply text), `tool_count` (number of tool calls in the reply) |
| `on_tool_start` | `request` (the provider's tool-call block), `tool_args` (the arguments as a dict) |
| `on_tool_complete` | `duration` (seconds) |
| `on_tool_error` | `duration` (seconds) |

The metadata does **not** contain token counts or cost. To read those, use `bots.observability.metrics`:

```python
from bots.observability import metrics

last = metrics.get_and_clear_last_metrics()
# {'input_tokens': ..., 'output_tokens': ..., 'cached_tokens': ..., 'cost': ..., 'duration': ...}
```

The metrics for an API call are recorded before `on_api_call_complete` runs, so a callback can read them there. `get_and_clear_last_metrics()` resets the values, and the values are shared by all bots in the process.

That one shared slot limits every example in this guide that calls `get_and_clear_last_metrics()`:

- **One consumer only.** The read clears the slot. If a callback reads it, a later reader gets zeros. The CLI is such a reader: with one of these callbacks attached, the CLI's own metrics display has nothing to show.
- **One bot at a time.** With bots running concurrently, another bot can record between this bot's API call and its callback. The callback then reports the other bot's tokens and cost, or zeros if another callback has already cleared the slot.

Use these examples for a single bot with a single consumer. Reliable figures per call for concurrent bots need a recording path of their own, which the framework does not have yet. See [COST_TRACKING.md](COST_TRACKING.md) and [Per-Bot Tracking](../observability_per_bot_tracking.md).

### Errors in Callbacks

An exception raised inside a callback does not stop the bot. Exceptions from the respond and API-call callbacks are logged as warnings; exceptions from the tool callbacks are ignored silently. `KeyboardInterrupt` is the exception to this: it passes through, and the bot still stores a result for every pending tool call before it re-raises.

### Callbacks and Saved Bots

Callbacks are not written to `.bot` files. A loaded bot has `callbacks=None`; assign them again after `load`.

Copies made with `bot * n` or `copy.deepcopy(bot)` share the original bot's callbacks object.

The parallel branch flows (`fp.par_branch`, `fp.par_branch_while`) run each branch on a bot that they load from a temporary save file. Those branch bots have no callbacks, so **callbacks are not called inside parallel branches**. `fp.par_dispatch` is different: it passes your original bots to the function you give it, so their callbacks run. The sequential flows (`fp.branch`, `fp.chain`, `fp.prompt_while`, ...) use the bot itself, and callbacks work there.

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
- `api_call.complete`
- `tool.start` / `tool.complete` / `tool.error`

The class also handles `api_call.start`, `api_call.error` and `step.{name}.start` / `.complete` / `.error`, but only if your own code calls those callbacks.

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
from bots.observability import metrics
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
        # Cost and tokens come from the metrics module, not from metadata.
        # Single bot, single consumer only: see "The metadata" section above.
        last = metrics.get_and_clear_last_metrics()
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

Callbacks are **not** called inside the parallel branch flows. `par_branch` and `par_branch_while` run each branch on a bot loaded from a temporary save file, and saved bots carry no callbacks. (`par_dispatch` uses the bots you pass in, so their callbacks do run.)

```python
from bots import AnthropicBot
from bots.flows import functional_prompts as fp
from bots.observability.callbacks import ProgressCallbacks

bot = AnthropicBot(callbacks=ProgressCallbacks(verbose=True))

# No progress output from the three branches
analyses, nodes = fp.par_branch(bot, [
    "Security analysis",
    "Performance analysis",
    "Code quality analysis"
])
```

If you need callbacks for each branch, use the sequential `fp.branch`. Metrics and tracing are still recorded for parallel branches.

### 4. Production Monitoring

Combine OpenTelemetry callbacks with custom metrics:

```python
from bots import AnthropicBot
from bots.observability import metrics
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
        # Monitor costs (read from the metrics module; metadata has no cost)
        cost = metrics.get_and_clear_last_metrics()['cost']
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

Track and alert on API costs:

```python
from bots.observability import metrics
from bots.observability.callbacks import BotCallbacks

class CostTrackingCallbacks(BotCallbacks):
    """Track API costs and alert on thresholds."""

    def __init__(self, daily_budget_usd=10.0):
        self.daily_budget = daily_budget_usd
        self.daily_cost = 0.0
        self.total_cost = 0.0

    def on_api_call_complete(self, metadata=None):
        # The cost of the call that just finished (metadata has no cost)
        cost = metrics.get_and_clear_last_metrics()['cost']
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

    def on_api_call_complete(self, metadata=None):
        # on_api_call_start is never called, so time the call from on_respond_start
        duration = time.time() - self.start_times['respond']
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
from bots.observability import metrics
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
        last = metrics.get_and_clear_last_metrics()
        self._write_audit('api_call', {
            'tool_count': metadata.get('tool_count') if metadata else None,
            'input_tokens': last['input_tokens'],
            'output_tokens': last['output_tokens'],
            'cost_usd': last['cost']
        })

# Use it
callbacks = AuditCallbacks(audit_file='bot_audit.jsonl')
bot = AnthropicBot(callbacks=callbacks)
```

---

## Summary

The callback system provides a powerful, flexible way to monitor and respond to bot operations:

- **12 callback methods**, seven of which the framework calls (respond, API-call complete, and tool events)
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
