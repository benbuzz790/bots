# Cost Tracking Guide

How the bots framework calculates the cost of LLM API calls, and how to read and reduce that cost.

## Table of Contents

- [Overview](#overview)
- [How Cost Calculation Works](#how-cost-calculation-works)
- [Pricing Data](#pricing-data)
- [Tracking Costs](#tracking-costs)
- [Querying Cost Metrics](#querying-cost-metrics)
- [Dashboard Setup](#dashboard-setup)
- [Cost Analysis Queries](#cost-analysis-queries)
- [Cost Optimization](#cost-optimization)
- [Provider-Specific Details](#provider-specific-details)

---

## Overview

Every API call that a bot makes is priced when the response arrives. The cost depends on:

- **Token usage** (input, output, cache reads and cache writes)
- **Model pricing** (USD per million tokens, from `bots/foundation/models.py`)
- **Prompt size**, for models with a long-context price tier
- **Provider** (Anthropic, OpenAI, Google)

The result is recorded in two places:

- In the process, where `metrics.get_total_cost()` reads it. This always works while metrics are enabled.
- In the OpenTelemetry metrics `bot.cost_usd` and `bot.cost_total_usd`, which are exported if you set a metrics exporter. See [SETUP.md](SETUP.md).

---

## How Cost Calculation Works

### Basic Formula

```
cost = (input_tokens  / 1_000_000) * input_price +
       (output_tokens / 1_000_000) * output_price +
       cache_cost
```

`input_tokens` is the uncached part of the prompt. Cached tokens are priced separately.

### Cache Pricing

```
cache_cost = (cache_read_tokens     / 1_000_000) * input_price * (1 - cache_discount) +
             (cache_creation_tokens / 1_000_000) * input_price * cache_creation_premium
```

| Provider | Cache read discount | Cache write premium | Example (input at $3.00 per 1M) |
|----------|--------------------|---------------------|---------------------------------|
| Anthropic | 90% (95% for Opus and Sonnet 5.5 and 5.6; 97.5% for Fable and Mythos 5.1 and 5.2) | 1.25x (2x for the 1-hour cache) | read $0.30, write $3.75 per 1M |
| OpenAI | 50% | none | read $1.50 per 1M |
| Google | 90% (75% for Gemini 2.0 and 1.5) | none | read $0.30 per 1M ($0.75 for Gemini 2.0 and 1.5) |

A cache read is cheaper than normal input. A cache write is more expensive on Anthropic, so caching pays off from the second request.

### Long-Context Tier

Some models cost more when the prompt is large. For these models, the whole call (input, output and cache tokens) is priced at the higher rates when the prompt is larger than the threshold.

The prompt size is `input_tokens + cache_read_tokens + cache_creation_tokens`. Cached tokens count toward the threshold, because the threshold is about the size of the prompt, not about what you pay for it.

Claude Haiku 5.5 is the one model with a tier at present:

| Prompt size | Input | Output |
|-------------|-------|--------|
| Up to 100,000 tokens | $0.10 | $0.50 |
| More than 100,000 tokens | $0.50 | $2.50 |

```python
from bots.observability.cost_calculator import calculate_cost

calculate_cost("anthropic", "claude-haiku-5-5", input_tokens=80_000, output_tokens=2_000)
# 0.009  (lower tier)

calculate_cost("anthropic", "claude-haiku-5-5", input_tokens=120_000, output_tokens=2_000)
# 0.065  (higher tier)

calculate_cost("anthropic", "claude-haiku-5-5", input_tokens=10_000, output_tokens=2_000,
               cache_read_tokens=110_000)
# 0.0155 (higher tier: the prompt is 120,000 tokens, although most of it is cached)
```

### Batch API Discount

`calculate_cost(..., is_batch=True)` halves the total. `bots.flows.batch` uses it: `batch_branch` records the batch price in the bot's metrics, and each `BatchResult` has its own `cost`. `BatchJob.results()` does not record metrics, because a job can be read more than once.

### 1-Hour Cache Writes

Anthropic's 1-hour cache costs 2x the input price to write, and the default 5-minute cache 1.25x. Pass the 1-hour part of `cache_creation_tokens` as `cache_creation_1h_tokens`. Bots read the split from the API's response.

---

## Pricing Data

Prices are stored on the `Model` enum in `bots/foundation/models.py` (also exported as `Engines`). That file is the single source of truth; the tables below are a snapshot from December 2026. Check the code for current values:

```python
from bots.observability.cost_calculator import get_pricing_info

get_pricing_info("anthropic", "claude-sonnet-4-6")
# {'provider': 'anthropic', ..., 'cost_input': 3.0, 'cost_output': 15.0}
```

All prices are USD per 1 million tokens.

### Anthropic (Claude)

| Model | Input | Output |
|-------|-------|--------|
| claude-haiku-5-5 | $0.10 ($0.50 above 100K) | $0.50 ($2.50 above 100K) |
| claude-sonnet-5-6, claude-sonnet-5-5 | $2.00 | $10.00 |
| claude-opus-5-6, claude-opus-5-5 | $4.00 | $20.00 |
| claude-sonnet-5 | $2.00 | $10.00 |
| claude-opus-5 | $5.00 | $25.00 |
| claude-opus-4-8, claude-opus-4-7, claude-opus-4-6 | $5.00 | $25.00 |
| claude-sonnet-4-6 | $3.00 | $15.00 |
| claude-opus-4-5-20251101 | $5.00 | $25.00 |
| claude-haiku-4-5-20251001 | $1.00 | $5.00 |

### OpenAI (GPT)

| Model | Input | Output |
|-------|-------|--------|
| gpt-5.2-instant, gpt-5.2-thinking, gpt-5.2-pro | $1.75 | $14.00 |
| gpt-4.1 | $2.00 | $8.00 |
| gpt-4o | $2.50 | $10.00 |
| gpt-4o-mini | $0.15 | $0.60 |

### Google (Gemini)

| Model | Input | Output |
|-------|-------|--------|
| gemini-3-pro-preview | $2.00 | $12.00 |
| gemini-3-flash-preview | $0.50 | $3.00 |
| gemini-2.5-pro | $1.25 | $10.00 |
| gemini-2.5-flash | $0.15 | $0.60 |
| gemini-2.5-flash-lite | $0.10 | $0.40 |

Retired models keep their prices in the registry, so old usage can still be priced. A bot cannot be created with a retired model.

---

## Tracking Costs

### Automatic Tracking

Costs are tracked automatically while metrics are enabled (the default):

```python
import time

from bots import AnthropicBot
from bots.observability import metrics

session_start = time.time()

bot = AnthropicBot()
bot.respond("Write a short story")

print(f"Cost so far: ${metrics.get_total_cost(session_start):.4f}")
print(metrics.get_total_tokens(session_start))
# {'input': ..., 'output': ..., 'cached': ..., 'total': ...}
```

`get_total_cost(t)` and `get_total_tokens(t)` add up everything recorded after the timestamp `t`, for all bots in the process. The history starts empty in each new Python process.

For Anthropic, `input` is the uncached part of the prompt, and `cached` is cache reads plus cache writes. The three numbers do not overlap.

To attribute cost to individual bots, see [Per-Bot Tracking](../observability_per_bot_tracking.md).

### What Each Bot Records

| Bot | Tokens | Cost |
|-----|--------|------|
| `AnthropicBot` | input, output, cached | Includes cache read discount, cache write premium and the long-context tier |
| `ChatGPT_Bot` | input, output, cached | Includes the cache read discount, from `usage.prompt_tokens_details.cached_tokens` |
| `GeminiBot` | input, output, cached | Includes the cache read discount, from `usage_metadata.cached_content_token_count` |

For all three bots, `input` is the uncached part of the prompt and `cached` is counted on top of it. OpenAI and Gemini report cached tokens as a part of the prompt count, so the bots subtract them before recording.

`GeminiBot` records `candidates_token_count` plus `thoughts_token_count` as output: Google bills thinking tokens at the output rate.

One limit remains: the cache discount is one figure per provider, not per model. OpenAI's 50% is the registry's figure for the models listed above; OpenAI's current price list no longer shows those models, so it could not be rechecked, and newer OpenAI models have a larger discount.

### Manual Cost Calculation

```python
from bots.observability.cost_calculator import calculate_cost

cost = calculate_cost(
    provider="anthropic",
    model="claude-sonnet-4-6",
    input_tokens=10_000,
    output_tokens=5_000,
)
print(f"Estimated cost: ${cost:.4f}")
# Output: Estimated cost: $0.1050
```

With cache tokens:

```python
cost = calculate_cost(
    provider="anthropic",
    model="claude-sonnet-4-6",
    input_tokens=1_000,           # uncached input
    output_tokens=500,
    cache_creation_tokens=2_000,  # written to the cache
    cache_read_tokens=8_000,      # read from the cache
)
# 0.0204
```

`calculate_cost` raises `ValueError` for an unknown provider or model. The older `cached_tokens` parameter is deprecated; use `cache_read_tokens`.

To estimate a cost from text before you send it, use `estimate_cost_from_text(provider, model, input_text, output_text)`. It assumes four characters per token, so the result is approximate.

---

## Querying Cost Metrics

### Metric Names

- `bot.cost_usd` - Histogram of the cost of each API call
- `bot.cost_total_usd` - Counter of cumulative cost

Both carry the attributes `provider` and `model`. In Prometheus, the names are `bot_cost_usd_*` and `bot_cost_total_usd`.

### Prometheus/Grafana Queries

**Total cost in last hour:**

```promql
sum(increase(bot_cost_total_usd[1h]))
```

**Cost by provider:**

```promql
sum by (provider) (rate(bot_cost_total_usd[5m]))
```

**Average cost per API call:**

```promql
sum(rate(bot_cost_total_usd[5m])) / sum(rate(bot_api_calls_total{status="success"}[5m]))
```

---

## Dashboard Setup

### Quick Start

For complete dashboard examples with importable JSON templates, see [DASHBOARDS.md](DASHBOARDS.md).

### Essential Panels

#### Total Cost (Today)

```promql
sum(increase(bot_cost_total_usd[24h]))
```

**Panel type:** Stat | **Unit:** USD ($)

#### Cost Rate (per minute)

```promql
sum(rate(bot_cost_total_usd[5m])) * 60
```

**Panel type:** Graph | **Unit:** USD/min

#### Cost by Provider

```promql
sum by (provider) (increase(bot_cost_total_usd[1h]))
```

**Panel type:** Pie chart | **Unit:** USD ($)

### Alert Rules

```yaml
groups:
  - name: cost_alerts
    rules:
      - alert: HighCostRate
        expr: sum(rate(bot_cost_total_usd[5m])) * 60 > 1.0
        for: 5m
        annotations:
          summary: "High cost rate detected"
```

For more alert examples, see the [SETUP.md alerting section](SETUP.md#alerting-rules).

---

## Cost Analysis Queries

### Advanced Prometheus Queries

#### Cost Breakdown by Model

```promql
sum by (model) (increase(bot_cost_total_usd[24h]))
```

**Use case:** Identify which models are driving costs

#### Cost Efficiency (Cost per Token)

```promql
sum by (provider) (increase(bot_cost_total_usd[1h])) /
  sum by (provider) (increase(bot_tokens_used[1h]))
```

**Use case:** Compare actual cost efficiency across providers

#### Hourly Cost Trend

```promql
sum(increase(bot_cost_total_usd[1h]))
```

**Use case:** Identify peak usage hours for cost optimization

#### Cost per API Call

```promql
sum(increase(bot_cost_total_usd[24h])) / sum(increase(bot_api_calls_total[24h]))
```

**Use case:** Track the average cost of a call over time

#### Cache Share of the Prompt

```promql
(sum(rate(bot_tokens_used{token_type="cached"}[5m])) or vector(0)) /
  ((sum(rate(bot_tokens_used{token_type="cached"}[5m])) or vector(0)) + sum(rate(bot_tokens_used{token_type="input"}[5m])))
```

The `or vector(0)` matters: the `cached` series exists only after a call has used the cache. Without the fallback, the query returns no data, not zero, when no call has used it.

**Use case:** See how much of the prompt goes through the cache. All three bots record cached tokens. For `AnthropicBot`, the `cached` count includes cache writes as well as cache reads, so this is an upper bound on the cache hit rate. `ChatGPT_Bot` and `GeminiBot` record cache reads only.

#### Provider Cost Comparison

```promql
topk(3, sum by (provider) (increase(bot_cost_total_usd[7d])))
```

**Use case:** Weekly cost comparison across providers

### Cost Anomaly Detection

#### Sudden Cost Spike

```promql
(sum(rate(bot_cost_total_usd[5m])) - (sum(rate(bot_cost_total_usd[5m] offset 1h)) or vector(0))) * 60 > 0.5
```

The `or vector(0)` gives a zero baseline when there is no data from an hour ago, so the alert can also fire for a process that started less than an hour before the spike.

**Alert threshold:** Cost rate increased by $0.50/min

#### Unusual Model Usage

```promql
sum by (model) (rate(bot_api_calls_total{model=~".*opus.*"}[5m])) * 60 > 10
```

**Alert threshold:** More than 10 calls/min to an expensive model

### Budget Tracking

#### Daily Budget Burn Rate

```promql
sum(increase(bot_cost_total_usd[24h])) / 10.0  # Assuming $10 daily budget
```

**Use case:** Track the fraction of the daily budget consumed

#### Projected Monthly Cost

```promql
sum(increase(bot_cost_total_usd[24h])) * 30
```

**Use case:** Forecast monthly costs based on current usage

### Dashboard Integration

All these queries can be visualized in Grafana. See [DASHBOARDS.md](DASHBOARDS.md) for dashboard JSON templates and panel configuration examples.

---

## Cost Optimization

### 1. Use Smaller Models

**Cost for 1M input + 500K output tokens (no caching):**

| Model | Cost | Use Case |
|-------|------|----------|
| gemini-2.5-flash | $0.45 | Simple tasks, cost-sensitive |
| gpt-4o-mini | $0.45 | Simple tasks, cost-sensitive |
| claude-haiku-5-5 | $0.35 with prompts up to 100K tokens; $1.75 above | Simple tasks, high volume |
| gpt-4.1 | $6.00 | General purpose |
| claude-sonnet-5-6 | $7.00 | Balanced performance |
| claude-opus-5-6 | $14.00 | Complex reasoning |

With Haiku 5.5, keep each prompt under 100,000 tokens where you can. A prompt above the threshold costs five times as much per token.

### 2. Leverage Caching

`AnthropicBot` uses prompt caching automatically. It marks the tool definitions and the conversation history, so a long conversation mostly reads from the cache:

```python
bot = AnthropicBot()

# First call: the prompt is written to the cache (1.25x input price)
bot.respond("Analyze this document...")

# Later calls: the earlier conversation is read from the cache (0.1x input price)
bot.respond("Now summarize the key points")
```

**Best practices:**

- ✅ Continue one conversation instead of starting a new bot for each question
- ✅ Keep the system message and tool set unchanged during a conversation
- ✅ Send follow-up requests within the provider's cache lifetime

### 3. Optimize Token Usage

**Limit output tokens:**

```python
bot = AnthropicBot(max_tokens=500)  # Limit output length
```

**Lower the effort for short, well-defined tasks:** thinking tokens are billed as output and count against `max_tokens`. `effort` is sent as `output_config.effort`:

```python
bot = AnthropicBot(effort="low")  # "low", "medium", "high", "xhigh" or "max"
```

**Monitor token efficiency:**

```promql
# Average tokens per API call
sum(rate(bot_tokens_used[5m])) / sum(rate(bot_api_calls_total[5m]))
```

### 4. Cost-Aware Model Selection

```python
from bots import AnthropicBot, Engines

def get_bot_for_task(complexity):
    if complexity == "simple":
        return AnthropicBot(model_engine=Engines.CLAUDE_HAIKU_LATEST)
    elif complexity == "medium":
        return AnthropicBot(model_engine=Engines.CLAUDE_SONNET_LATEST)
    else:
        return AnthropicBot(model_engine=Engines.CLAUDE_OPUS_LATEST)
```

The `CLAUDE_*_LATEST` members resolve to the newest model of that family when the bot is created. To pin a model, use a specific member such as `Engines.CLAUDE55_HAIKU`.

**Track model selection effectiveness:**

```promql
# Cost per model
sum by (model) (rate(bot_cost_total_usd[1h]))
```

### 5. Set Cost Budgets and Alerts

**Daily budget alert:**

```yaml
- alert: DailyBudgetExceeded
  expr: sum(increase(bot_cost_total_usd[24h])) > 10.0
  annotations:
    summary: "Daily cost budget of $10 exceeded"
```

**In-process budget check:**

```python
import time
from bots.observability import metrics

start = time.time()
BUDGET_USD = 5.00

for task in tasks:
    if metrics.get_total_cost(start) > BUDGET_USD:
        print("Budget used up; stopping")
        break
    bot.respond(task)
```

---

## Provider-Specific Details

### Anthropic

- Cache reads cost 10% of the input price for most models, 5% for Opus and Sonnet 5.5 and 5.6, and 2.5% for Fable and Mythos 5.1 and 5.2. Cache writes cost 125%, or 200% for the 1-hour cache.
- Caching is automatic, and the recorded cost includes it.
- Haiku 5.5 has a long-context tier above 100,000 prompt tokens.

### OpenAI

- Cache reads cost 50% of the input price (one figure for every OpenAI model in the registry).
- Caching is automatic. `ChatGPT_Bot` reads the cached token count from each response, and the recorded cost includes the discount.

### Google (Gemini)

- Cache reads cost 10% of the input price for Gemini 2.5 and later (Google's price list, December 2026).
- For Gemini 2.0 and 1.5 models, cache reads cost 25% of the input price. Google's current page no longer lists these models, so the cost calculator keeps the rate they had. The rule is in `PROVIDER_DISCOUNTS["google"]["cache_discount_by_prefix"]`; `get_cache_discount(provider, model)` returns the discount for a model.
- `GeminiBot` reads the cached token count from each response, and the recorded cost includes the discount. The hourly storage price of explicit caches is not recorded.

---

## Next Steps

- [Dashboard Examples](DASHBOARDS.md) - Grafana dashboards and templates
- [Setup Guide](SETUP.md) - Configure OpenTelemetry exporters and alerting
- [Per-Bot Tracking](../observability_per_bot_tracking.md) - Attribute cost to individual bots
- [Callbacks Guide](CALLBACKS.md) - Hook into bot operations

---

**Last Updated**: December 2026
**Pricing Data**: `bots/foundation/models.py`, snapshot of December 2026
