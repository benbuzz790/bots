# Per-Bot Observability Tracking

## Overview

`bots.observability.metrics` can keep separate token and cost totals for each bot, so that concurrent bots do not mix their numbers.

**This is opt-in.** A bot has a `bot_id` attribute, which is `None` by default. Set it, and the built-in bot classes (`AnthropicBot`, `ChatGPT_Bot`, `GeminiBot`) pass it with every metric they record: tokens, cost, API calls, errors, response time, message building and tool runs.

```python
from bots import AnthropicBot
from bots.observability import metrics

bot = AnthropicBot()
bot.bot_id = "reviewer"

bot.respond("Review this function.")

metrics.get_bot_cost("reviewer")     # cost of this bot only
metrics.get_bot_tokens("reviewer")   # {'input': ..., 'output': ..., 'cached': ..., 'total': ...}
```

A bot without a `bot_id` appears in the global totals (`get_total_tokens`, `get_total_cost`) only. A bot with one appears in both.

The `bot_id` is saved with the bot. Copies (`bot * n`, `copy.deepcopy`, and the branch copies of the parallel functional prompts) keep the same `bot_id`, so their usage adds up under one id. Give a copy its own id if you want to see it separately:

```python
workers = bot * 3
for i, worker in enumerate(workers):
    worker.bot_id = f"reviewer-{i}"
```

You can also call the `record_*` functions with a `bot_id` yourself, as the examples below show.

### Record each call once

Every recording without `per_bot_only` goes into the global totals. The built-in bots record each API call themselves, so if your code records the same usage again, the global totals count it twice. There are two correct ways to get per-bot numbers:

- Set `bot.bot_id`. The bot then records each call once, under the global totals and under its id.
- If the call is already recorded and you only want to attribute it to a bot afterwards, pass `per_bot_only=True`. The usage is added to that bot's totals only:

```python
metrics.record_tokens(1000, 50, "openai", "gpt-4.1", bot_id="worker-1", per_bot_only=True)
metrics.record_cost(0.0024, "openai", "gpt-4.1", bot_id="worker-1", per_bot_only=True)
```

### The last call of one bot

`bot.last_metrics` holds the tokens, cost and duration of that bot's most recent API call. It belongs to the bot, reading does not clear it, and it is correct when bots run in parallel threads. It needs no `bot_id`. Callbacks get the same dict as `metadata["metrics"]` in `on_api_call_complete`.

To collect what a block of code records in the current thread, use `metrics.capture_call_metrics()`:

```python
with metrics.capture_call_metrics() as usage:
    bot.respond("Review this function.")
usage["cost"]   # cost of the calls made inside the block, in this thread
```

Captures nest. Your capture receives everything recorded inside it, including what a bot records in the capture it opens around each API call, and each value is counted once. A bot's own capture (opened with `owner=bot`) receives only that bot's calls: if a tool makes a second bot respond, the second bot's usage goes to the second bot and to your capture, not to the first bot.

## Problem Statement

When several bots run concurrently, the global metrics cannot tell them apart. `get_and_clear_last_metrics()` without a `bot_id` returns the most recent recording in the process, whichever bot made it, and then clears it for every bot. Use `bot.last_metrics`, or a `bot_id`, when more than one bot runs.

**Before (Global Only):**
```python
# Bot A records: 100 tokens, $0.015
# Bot B records: 200 tokens, $0.025
# Bot A calls get_and_clear_last_metrics() -> Gets Bot B's metrics!
# Result: Incorrect cost attribution
```

## Solution

Per-bot metrics isolation using bot_id parameter:

**After (Per-Bot Tracking):**
```python
# Bot A records with bot_id="bot_a"
metrics.record_tokens(..., bot_id="bot_a")
metrics.record_cost(..., bot_id="bot_a")

# Bot B records with bot_id="bot_b"
metrics.record_tokens(..., bot_id="bot_b")
metrics.record_cost(..., bot_id="bot_b")

# Each bot gets only its own metrics
bot_a_cost = metrics.get_bot_cost("bot_a")  # $0.015
bot_b_cost = metrics.get_bot_cost("bot_b")  # $0.025
```

## API Reference

### Recording Functions

All recording functions accept an optional `bot_id` parameter:

```python
def record_tokens(
    input_tokens: int,
    output_tokens: int,
    provider: str,
    model: str,
    cached_tokens: int = 0,
    bot_id: Optional[str] = None,
    per_bot_only: bool = False,  # True: add to the bot's totals only (needs bot_id)
)

def record_cost(
    cost: float,
    provider: str,
    model: str,
    bot_id: Optional[str] = None,
    per_bot_only: bool = False,  # True: add to the bot's totals only (needs bot_id)
)

def record_api_call(
    duration: float,
    provider: str,
    model: str,
    status: str = "success",
    bot_id: Optional[str] = None,
)

def record_tool_execution(
    duration: float,
    tool_name: str,
    success: bool = True,
    bot_id: Optional[str] = None,
)

def record_message_building(
    duration: float,
    provider: str,
    model: str,
    bot_id: Optional[str] = None,
)

def record_response_time(
    duration: float,
    provider: str,
    model: str,
    success: bool = True,
    bot_id: Optional[str] = None,
)

def record_error(
    error_type: str,
    provider: str,
    operation: str,
    bot_id: Optional[str] = None,
)

def record_tool_failure(
    tool_name: str,
    error_type: str,
    bot_id: Optional[str] = None,
)
```

### Query Functions

```python
def get_bot_tokens(bot_id: str, since_timestamp: float = 0.0) -> Dict[str, int]:
    """Get token usage for a specific bot since a given timestamp.

    Args:
        bot_id: Unique identifier for the bot
        since_timestamp: Unix timestamp (from time.time()). Only metrics recorded after
                        this time will be included. Defaults to 0.0 (all history).

    Returns:
        dict: Dictionary with keys:
            - 'input': Total input tokens for this bot
            - 'output': Total output tokens for this bot
            - 'cached': Total cached tokens for this bot
            - 'total': Sum of input + output + cached tokens
    """

def get_bot_cost(bot_id: str, since_timestamp: float = 0.0) -> float:
    """Get total cost for a specific bot since a given timestamp.

    Args:
        bot_id: Unique identifier for the bot
        since_timestamp: Unix timestamp (from time.time()). Only costs recorded after
                        this time will be included. Defaults to 0.0 (all history).

    Returns:
        float: Total cost in USD for this bot since the given timestamp
    """

def clear_bot_metrics(bot_id: str):
    """Clear all metrics for a specific bot.

    Use this to reset a bot's metrics tracking, useful when reusing bot IDs
    or cleaning up after bot execution completes.

    Args:
        bot_id: Unique identifier for the bot
    """

def get_all_bot_ids() -> List[str]:
    """Get list of all bot IDs that have recorded metrics.

    Returns:
        list: List of bot IDs (strings)
    """

def get_and_clear_last_metrics(bot_id: Optional[str] = None):
    """Get the last recorded metrics and clear them.

    Without a bot_id this reads one slot shared by the whole process. When several
    bots run at once, the values can belong to another bot, and reading clears them
    for every reader. Prefer bot.last_metrics or capture_call_metrics().

    Args:
        bot_id: Optional bot identifier. If provided, returns and clears bot-specific metrics.
                If None, returns and clears global metrics (backward compatibility).

    Returns:
        dict: Dictionary with keys: input_tokens, output_tokens, cached_tokens, cost, duration
    """

@contextmanager
def capture_call_metrics(owner: Any = None) -> Iterator[Dict[str, float]]:
    """Collect what is recorded inside the with block, in this thread only.

    Yields a dict with the keys input_tokens, output_tokens, cached_tokens, cost
    and duration (the last call's). Other threads do not change it. Captures nest:
    a capture without an owner receives everything recorded inside it; a capture
    with an owner receives only what is recorded while it is the innermost owned one.
    """
```

Each bot also has a read-only `last_metrics` property with the same keys, for its most recent API call.

## Usage Examples

### Basic Per-Bot Tracking

```python
from bots.observability import metrics
import time

# Start tracking for bot_1
session_start = time.time()

# Record metrics with bot_id
metrics.record_tokens(
    input_tokens=1000,
    output_tokens=500,
    provider="anthropic",
    model="claude-sonnet-4-6",
    bot_id="bot_1"
)

metrics.record_cost(
    cost=0.015,
    provider="anthropic",
    model="claude-sonnet-4-6",
    bot_id="bot_1"
)

# Query bot-specific metrics
bot_1_tokens = metrics.get_bot_tokens("bot_1", session_start)
print(f"Bot 1 tokens: {bot_1_tokens['total']}")

bot_1_cost = metrics.get_bot_cost("bot_1", session_start)
print(f"Bot 1 cost: ${bot_1_cost:.4f}")
```

### Concurrent Bot Execution

```python
import threading
from bots.observability import metrics

def bot_worker(bot_id: str, num_calls: int):
    """Simulate a bot making multiple API calls."""
    for i in range(num_calls):
        # Each bot records with its own bot_id
        metrics.record_tokens(
            input_tokens=100 + i,
            output_tokens=50 + i,
            provider="anthropic",
            model="claude-sonnet-4-6",
            bot_id=bot_id
        )

        metrics.record_cost(
            cost=0.001 * (i + 1),
            provider="anthropic",
            model="claude-sonnet-4-6",
            bot_id=bot_id
        )

# Create threads for concurrent bots
threads = []
for i in range(5):
    bot_id = f"bot_{i}"
    thread = threading.Thread(target=bot_worker, args=(bot_id, 10))
    threads.append(thread)
    thread.start()

# Wait for completion
for thread in threads:
    thread.join()

# Query each bot's metrics independently
for i in range(5):
    bot_id = f"bot_{i}"
    cost = metrics.get_bot_cost(bot_id)
    tokens = metrics.get_bot_tokens(bot_id)
    print(f"{bot_id}: ${cost:.4f}, {tokens['total']} tokens")
```

### Portfolio Manager Scenario

```python
from bots.observability import metrics
import time

class WorkOrderBot:
    def __init__(self, work_order_id: str):
        self.bot_id = f"wo_{work_order_id}"
        self.start_time = time.time()

    def execute(self):
        # Record metrics with bot_id
        metrics.record_tokens(
            input_tokens=5000,
            output_tokens=2000,
            provider="anthropic",
            model="claude-sonnet-4-6",
            bot_id=self.bot_id
        )

        metrics.record_cost(
            cost=0.035,
            provider="anthropic",
            model="claude-sonnet-4-6",
            bot_id=self.bot_id
        )

    def get_metrics(self):
        return {
            "tokens": metrics.get_bot_tokens(self.bot_id, self.start_time),
            "cost": metrics.get_bot_cost(self.bot_id, self.start_time)
        }

# Execute multiple work orders concurrently
bots = [WorkOrderBot(f"WO{i:03d}") for i in range(10)]

for bot in bots:
    bot.execute()

# Get accurate per-bot metrics
for bot in bots:
    metrics_data = bot.get_metrics()
    print(f"{bot.bot_id}: ${metrics_data['cost']:.4f}")
```

### Cleanup After Bot Execution

```python
from bots.observability import metrics

# Execute bot
bot_id = "temporary_bot"
metrics.record_cost(0.015, "anthropic", "claude-sonnet-4-6", bot_id=bot_id)

# Get final metrics
final_cost = metrics.get_bot_cost(bot_id)
print(f"Final cost: ${final_cost:.4f}")

# Clean up
metrics.clear_bot_metrics(bot_id)

# Verify cleanup
assert metrics.get_bot_cost(bot_id) == 0.0
```

### Monitoring All Active Bots

```python
from bots.observability import metrics

# Get all bot IDs that have recorded metrics
bot_ids = metrics.get_all_bot_ids()

# Generate report for all bots
for bot_id in bot_ids:
    cost = metrics.get_bot_cost(bot_id)
    tokens = metrics.get_bot_tokens(bot_id)
    print(f"{bot_id}:")
    print(f"  Cost: ${cost:.4f}")
    print(f"  Tokens: {tokens['total']}")
    print(f"  Input: {tokens['input']}, Output: {tokens['output']}")
```

## Global Metrics

Recordings without a `bot_id` count toward the global totals only. Recordings with a `bot_id` count toward the global totals and the bot's totals, unless you pass `per_bot_only=True`:

```python
# No bot_id: global totals only
metrics.record_tokens(100, 50, "anthropic", "claude-sonnet-4-6")
metrics.record_cost(0.015, "anthropic", "claude-sonnet-4-6")

# Global totals include every recording, with or without bot_id
global_tokens = metrics.get_total_tokens(session_start)
global_cost = metrics.get_total_cost(session_start)
last_metrics = metrics.get_and_clear_last_metrics()
```

## Thread Safety

All per-bot metrics functions are thread-safe:

- One lock (`_metrics_lock`) guards all reads and writes
- `get_and_clear_last_metrics()` reads and clears in one step
- `bot.last_metrics` and `capture_call_metrics()` are filled per thread (a `ContextVar`), so a call in one thread never changes the numbers of a call in another

## Implementation Details

### Data Structure

```python
# Per-bot metrics storage
_bot_metrics: Dict[str, Dict] = {
    "bot_1": {
        "last_metrics": {
            "input_tokens": 100,
            "output_tokens": 50,
            "cached_tokens": 0,
            "cost": 0.015,
            "duration": 2.5
        },
        "history": [
            (timestamp, input_tokens, output_tokens, cached_tokens, cost),
            ...
        ]
    },
    "bot_2": { ... }
}
```

### Timestamp Filtering

- Uses `>` (strictly greater than) for timestamp comparison
- To include recordings at exactly `start_time`, use `start_time - 0.001`
- Consistent with global metrics behavior

### Memory Management

- Metrics accumulate in memory during process lifetime
- Use `clear_bot_metrics(bot_id)` to free memory for completed bots
- Global `reset_metrics()` clears all metrics (test use only). To change the metric reader in a running application, use `configure_metrics()`, which keeps the totals

## Best Practices

1. **Use Unique Bot IDs**: Ensure each concurrent bot has a unique identifier
   ```python
   bot_id = f"bot_{uuid.uuid4()}"  # Guaranteed unique
   ```

2. **Clean Up After Completion**: Clear metrics for long-running processes
   ```python
   try:
       # Execute bot
       execute_bot(bot_id)
   finally:
       # Clean up
       metrics.clear_bot_metrics(bot_id)
   ```

3. **Timestamp Management**: Capture start time before any recordings
   ```python
   start_time = time.time()
   # ... record metrics ...
   cost = metrics.get_bot_cost(bot_id, start_time)
   ```

4. **Error Handling**: Record errors with bot_id for debugging
   ```python
   try:
       # Bot execution
       pass
   except Exception as e:
       metrics.record_error(
           error_type=type(e).__name__,
           provider="anthropic",
           operation="respond",
           bot_id=bot_id
       )
   ```

## Testing

See `tests/integration/test_concurrent_observability.py` for comprehensive test coverage:

- Per-bot token tracking
- Per-bot cost tracking
- Timestamp filtering
- Concurrent bot execution
- Thread safety stress tests
- Backward compatibility
- Mixed global and per-bot metrics

Run tests:
```bash
pytest tests/integration/test_concurrent_observability.py -v
```

## Migration Guide

### From Global to Per-Bot Tracking

**Before:**
```python
# Global tracking only
metrics.record_cost(0.015, "anthropic", "claude-sonnet-4-6")
cost = metrics.get_total_cost(session_start)
```

**After:**
```python
# Per-bot tracking
bot_id = "my_bot_instance"
metrics.record_cost(0.015, "anthropic", "claude-sonnet-4-6", bot_id=bot_id)
cost = metrics.get_bot_cost(bot_id, session_start)
```

### Gradual Migration

You can mix global and per-bot tracking:

```python
# Some bots use bot_id
metrics.record_cost(0.015, "anthropic", "claude-sonnet-4-6", bot_id="bot_1")

# Some don't (backward compatible)
metrics.record_cost(0.025, "anthropic", "claude-sonnet-4-6")

# Query separately
bot_1_cost = metrics.get_bot_cost("bot_1")  # Only bot_1's costs
global_cost = metrics.get_total_cost(0.0)   # All costs (including bot_1)
```

## Performance Considerations

- **Memory**: O(n) where n = number of metric recordings per bot
- **Lookup**: O(1) for bot_id lookup (dictionary-based)
- **Thread Safety**: Minimal lock contention (single lock for all operations)
- **Queries**: `get_bot_tokens` and `get_bot_cost` scan the bot's whole history on each call

## Troubleshooting

### Issue: Bot metrics showing zero

**Cause**: No `bot_id` was passed when the metrics were recorded. A built-in bot passes one only if its `bot_id` attribute is set.

**Solution**: Set `bot.bot_id = "my_bot"` before the bot responds, or record with the `bot_id` parameter in your own code:
```python
metrics.record_cost(0.015, "anthropic", "claude-sonnet-4-6", bot_id="my_bot")
```

### Issue: Global totals are about twice what you expect

**Cause**: A built-in bot recorded each call, and your code recorded the same usage again with a `bot_id`. Both recordings count toward the global totals.

**Solution**: Record each call once. Set `bot.bot_id` and let the bot record its calls. If you attribute calls that are already recorded, pass `per_bot_only=True` to `record_tokens` and `record_cost`.

### Issue: Metrics from multiple bots mixed together

**Cause**: Using same bot_id for different bots

**Solution**: Use unique bot IDs:
```python
import uuid
bot_id = f"bot_{uuid.uuid4()}"
```

### Issue: Timestamp filtering not working

**Cause**: Using `>=` semantics with `>` comparison

**Solution**: Get timestamp slightly before recording:
```python
start_time = time.time() - 0.001  # Ensure > comparison works
```

## Related Documentation

- [Setup Guide](observability/SETUP.md) - Exporters and environment variables
- [Cost Tracking](observability/COST_TRACKING.md) - How costs are calculated
- [Dashboards](observability/DASHBOARDS.md) - Metric list and queries
- [Callbacks](observability/CALLBACKS.md) - Hooks into bot operations
