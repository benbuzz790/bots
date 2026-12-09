# OpenTelemetry Setup Guide

Complete guide for setting up OpenTelemetry observability in the bots framework.

## Table of Contents

- [Quick Start](#quick-start)
- [Console Exporter (Development)](#console-exporter-development)
- [OTLP Exporter (Production)](#otlp-exporter-production)
- [Jaeger Setup](#jaeger-setup)
- [Grafana + Prometheus Setup](#grafana--prometheus-setup)
- [Cloud Provider Integration](#cloud-provider-integration)
- [Environment Variables Reference](#environment-variables-reference)
- [Troubleshooting](#troubleshooting)

---

## Quick Start

The framework records OpenTelemetry traces and metrics for every bot. `opentelemetry-api` and `opentelemetry-sdk` are installed with the package.

By default, tracing and metrics are **on**, and both exporters are **`none`**. Spans and metrics are created in the process, but nothing is printed or sent until you choose an exporter:

```bash
export BOTS_OTEL_EXPORTER=console          # traces: console, otlp or none
export BOTS_OTEL_METRICS_EXPORTER=otlp     # metrics: console, otlp or none
```

The `otlp` exporters need one more package, which the core installation does not include. Without it, the framework falls back to the console exporter:

```bash
pip install opentelemetry-exporter-otlp-proto-grpc
```

```python
from bots import AnthropicBot

bot = AnthropicBot()
response = bot.respond("Hello!")
```

**Set the variables before Python starts.** Tracing and metrics initialize once, when `bots` is first imported. A variable that you set later in the same process is not read. To add an exporter from code, see [Custom exporters](#custom-exporters).

**Disable observability:**

```bash
export OTEL_SDK_DISABLED=true   # no tracing and no OpenTelemetry metrics
```

`OTEL_SDK_DISABLED=true` turns off metrics too, even with `BOTS_OTEL_METRICS_ENABLED=true`: the OpenTelemetry SDK then gives the framework a no-op meter, so no metrics are exported.

To disable tracing for one bot only, pass `enable_tracing=False` to its constructor. That bot then creates no spans at all: no response or API spans, and no tool spans.

### What is recorded

**Spans:**

| Span | Created by | Main attributes |
|------|-----------|-----------------|
| `bot.respond` | every `bot.respond()` call | `bot.name`, `bot.model`, `prompt.length`, `prompt.role` |
| `bot._cvsn_respond` | each request/response round | `tool.request_count`, `tool.result_count` |
| `mailbox.send_message` | each API call (Anthropic and OpenAI bots) | `provider`, `model`, `input_tokens`, `output_tokens`, cache token counts (Anthropic) |
| `tools.execute_all` | each batch of tool calls | `tool.count` |
| `tool.<name>` | each tool call | `tool.name`, `tool.status`, `tool.result_length`, `tool.error_type` |

`GeminiBot` records metrics for its API calls but creates no `mailbox.send_message` span.

**Metrics:** see the list in [DASHBOARDS.md](DASHBOARDS.md#available-metrics).

### The CLI

`python -m bots.dev` turns console span export off when it starts, even if `BOTS_OTEL_EXPORTER=console` is set. Span output is too verbose for an interactive session. The CLI shows token counts and cost itself; `/verbose` and `/quiet` control that display. OTLP export is not affected.

---

## Console Exporter (Development)

The console exporter prints each finished span to stdout as JSON. It needs no infrastructure.

### Setup

**1. Configure environment:**

```bash
export BOTS_OTEL_EXPORTER=console
```

**2. Run your bot:**

```python
from bots import AnthropicBot

bot = AnthropicBot()
response = bot.respond("What is 2+2?")
```

**Expected output (one block per span, shortened):**

```json
{
    "name": "bot.respond",
    "context": {
        "trace_id": "0x1234...",
        "span_id": "0x5678..."
    },
    "attributes": {
        "bot.name": "Claude",
        "bot.model": "claude-sonnet-4-6",
        "prompt.length": 12,
        "prompt.role": "user"
    }
}
```

### Console metrics

`BOTS_OTEL_METRICS_EXPORTER=console` uses a short one-line summary (tokens, cost, API time), written once per minute. It prints only after you turn it on:

```python
from bots.observability import metrics

metrics.set_metrics_verbose(True)
```

To read the numbers directly in code, use `metrics.get_total_tokens()` and `metrics.get_total_cost()`. See [COST_TRACKING.md](COST_TRACKING.md#tracking-costs).

### Advantages

- ✅ Zero infrastructure required
- ✅ Immediate feedback
- ✅ No network dependencies

### Disadvantages

- ❌ No persistence
- ❌ No visualization
- ❌ Very verbose: one JSON block per span

---

## OTLP Exporter (Production)

The OpenTelemetry Protocol (OTLP) exporter sends telemetry to a collector or to any backend that accepts OTLP over gRPC.

### Setup

**1. Install dependencies:**

```bash
pip install opentelemetry-exporter-otlp-proto-grpc
```

If this package is missing, the framework falls back to the console exporter for traces, and to the console summary for metrics.

**2. Configure environment:**

```bash
export BOTS_OTEL_EXPORTER=otlp
export BOTS_OTEL_METRICS_EXPORTER=otlp
export OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4317
```

Traces are sent in batches. Metrics are sent once per minute.

**3. Run an OTLP collector:**

Use the OpenTelemetry Collector as a central aggregation point:

```yaml
# otel-collector-config.yaml
receivers:
  otlp:
    protocols:
      grpc:
        endpoint: 0.0.0.0:4317
      http:
        endpoint: 0.0.0.0:4318

processors:
  batch:
    timeout: 10s

exporters:
  debug:
    verbosity: detailed
  otlp/jaeger:
    endpoint: jaeger:4317
    tls:
      insecure: true

service:
  pipelines:
    traces:
      receivers: [otlp]
      processors: [batch]
      exporters: [debug, otlp/jaeger]
    metrics:
      receivers: [otlp]
      processors: [batch]
      exporters: [debug]
```

**4. Start the collector:**

```bash
docker run -p 4317:4317 -p 4318:4318 \
  -v $(pwd)/otel-collector-config.yaml:/etc/otel-collector-config.yaml \
  otel/opentelemetry-collector:latest \
  --config=/etc/otel-collector-config.yaml
```

### Advantages

- ✅ Industry standard protocol
- ✅ Vendor-neutral
- ✅ Supports all telemetry types
- ✅ Flexible routing and processing

---

## Jaeger Setup

Jaeger provides distributed tracing visualization with a powerful UI.

### Docker Compose Setup

**1. Create `docker-compose.yml`:**

```yaml
version: '3.8'

services:
  jaeger:
    image: jaegertracing/all-in-one:latest
    ports:
      - "16686:16686"  # Jaeger UI
      - "4317:4317"    # OTLP gRPC
      - "4318:4318"    # OTLP HTTP
    environment:
      - COLLECTOR_OTLP_ENABLED=true
```

**2. Start Jaeger:**

```bash
docker-compose up -d
```

**3. Configure your bot:**

```bash
export BOTS_OTEL_EXPORTER=otlp
export OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4317
```

**4. Run your bot and view traces:**

Open <http://localhost:16686> in your browser. The service name is `bots` unless you set `OTEL_SERVICE_NAME`.

Jaeger accepts OTLP directly, so this is the only supported route. There is no `jaeger` exporter: `BOTS_OTEL_EXPORTER=jaeger` logs a warning that names the supported values, and no spans are exported.

### Jaeger UI Features

- **Trace Search**: Find traces by service, operation, tags
- **Trace Timeline**: Visualize span relationships and durations
- **Service Dependencies**: See how services interact
- **Performance Analysis**: Identify bottlenecks

---

## Grafana + Prometheus Setup

Combine Grafana and Prometheus for powerful metrics visualization and alerting.

### Docker Compose Setup

**1. Create `docker-compose.yml`:**

```yaml
version: '3.8'

services:
  prometheus:
    image: prom/prometheus:latest
    ports:
      - "9090:9090"
    volumes:
      - ./prometheus.yml:/etc/prometheus/prometheus.yml
      - prometheus-data:/prometheus
    command:
      - '--config.file=/etc/prometheus/prometheus.yml'
      - '--storage.tsdb.path=/prometheus'

  grafana:
    image: grafana/grafana:latest
    ports:
      - "3000:3000"
    environment:
      - GF_SECURITY_ADMIN_PASSWORD=admin
    volumes:
      - grafana-data:/var/lib/grafana
    depends_on:
      - prometheus

  otel-collector:
    image: otel/opentelemetry-collector-contrib:latest
    ports:
      - "4317:4317"
      - "4318:4318"
      - "8889:8889"  # Prometheus metrics
    volumes:
      - ./otel-collector-config.yaml:/etc/otel-collector-config.yaml
    command: ["--config=/etc/otel-collector-config.yaml"]

volumes:
  prometheus-data:
  grafana-data:
```

**2. Create `prometheus.yml`:**

```yaml
global:
  scrape_interval: 15s

scrape_configs:
  - job_name: 'otel-collector'
    static_configs:
      - targets: ['otel-collector:8889']
```

**3. Create `otel-collector-config.yaml`:**

```yaml
receivers:
  otlp:
    protocols:
      grpc:
        endpoint: 0.0.0.0:4317

processors:
  batch:

exporters:
  prometheus:
    endpoint: "0.0.0.0:8889"
    # Keep the metric names as the framework defines them. Without this, the collector
    # appends unit suffixes (_seconds, _total) and the queries in these guides do not match.
    # Collector v0.154.0 and later ignore the older `add_metric_suffixes: false` setting.
    translation_strategy: UnderscoreEscapingWithoutSuffixes
  debug:
    verbosity: basic

service:
  pipelines:
    metrics:
      receivers: [otlp]
      processors: [batch]
      exporters: [prometheus, debug]
```

**4. Start the stack:**

```bash
docker-compose up -d
```

**5. Configure your bot:**

```bash
export BOTS_OTEL_METRICS_EXPORTER=otlp
export OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4317
```

The framework has no direct Prometheus exporter. Metrics go to the collector by OTLP, and Prometheus scrapes the collector.

**6. Access dashboards:**

- Grafana: <http://localhost:3000> (admin/admin)
- Prometheus: <http://localhost:9090>

### Grafana Dashboard Setup

**1. Add Prometheus data source:**

- Go to Configuration → Data Sources
- Add Prometheus
- URL: `http://prometheus:9090`
- Save & Test

**2. Import dashboard:**

Create a new dashboard with these panels:

**API Call Duration:**

```promql
histogram_quantile(0.95,
  rate(bot_api_call_duration_bucket[5m])
)
```

**Total Cost:**

```promql
sum(rate(bot_cost_total_usd[5m])) * 60
```

**Error Rate:**

```promql
rate(bot_errors_total[5m])
```

**Token Usage:**

```promql
rate(bot_tokens_used[5m])
```

Prometheus replaces the dots in metric names with underscores (`bot.tokens_used` becomes `bot_tokens_used`). See [DASHBOARDS.md](DASHBOARDS.md#available-metrics) for the full list.

### Alerting Rules

Prometheus alerting rules help you proactively monitor bot operations and catch issues before they impact users.

#### Setting Up Alerting

**1. Create `prometheus-alerts.yml`:**

```yaml
groups:
  - name: bot_cost_alerts
    interval: 30s
    rules:
      - alert: HighCostRate
        expr: rate(bot_cost_total_usd[5m]) > 0.10
        for: 5m
        labels:
          severity: warning
          category: cost
        annotations:
          summary: "Bot API costs are high"
          description: "Cost rate is ${{ $value | humanize }}/min (threshold: $0.10/min)"

      - alert: CriticalCostRate
        expr: rate(bot_cost_total_usd[5m]) > 0.50
        for: 2m
        labels:
          severity: critical
          category: cost
        annotations:
          summary: "Bot API costs are critically high"
          description: "Cost rate is ${{ $value | humanize }}/min (threshold: $0.50/min)"

      - alert: DailyCostBudgetExceeded
        expr: increase(bot_cost_total_usd[24h]) > 50.0
        labels:
          severity: warning
          category: cost
        annotations:
          summary: "Daily cost budget exceeded"
          description: "Total cost in last 24h: ${{ $value | humanize }} (budget: $50)"

      - alert: UnexpectedCostSpike
        expr: |
          rate(bot_cost_total_usd[5m]) >
          (avg_over_time(rate(bot_cost_total_usd[5m])[1h:5m]) * 3)
        for: 5m
        labels:
          severity: warning
          category: cost
        annotations:
          summary: "Unexpected cost spike detected"
          description: "Current cost rate is 3x the hourly average"

  - name: bot_error_alerts
    interval: 30s
    rules:
      - alert: HighErrorRate
        expr: rate(bot_errors_total[5m]) > 0.1
        for: 5m
        labels:
          severity: warning
          category: errors
        annotations:
          summary: "Bot error rate is high"
          description: "Error rate: {{ $value | humanize }} errors/sec"

      - alert: CriticalErrorRate
        expr: rate(bot_errors_total[5m]) > 1.0
        for: 2m
        labels:
          severity: critical
          category: errors
        annotations:
          summary: "Bot error rate is critical"
          description: "Error rate: {{ $value | humanize }} errors/sec"

      - alert: ToolFailureSpike
        expr: rate(bot_tool_failures_total[5m]) > 0.5
        for: 5m
        labels:
          severity: warning
          category: errors
        annotations:
          summary: "Tool failures are elevated"
          description: "Tool failure rate: {{ $value | humanize }} failures/sec"

      - alert: APIErrorsByProvider
        expr: |
          sum by (provider) (rate(bot_errors_total[5m])) > 0.1
        for: 5m
        labels:
          severity: warning
          category: errors
        annotations:
          summary: "High error rate for {{ $labels.provider }}"
          description: "{{ $labels.provider }} errors: {{ $value | humanize }}/sec"

  - name: bot_performance_alerts
    interval: 30s
    rules:
      - alert: SlowAPIResponses
        expr: |
          histogram_quantile(0.95,
            rate(bot_api_call_duration_bucket[5m])
          ) > 30
        for: 5m
        labels:
          severity: warning
          category: performance
        annotations:
          summary: "API response times are slow"
          description: "P95 latency: {{ $value | humanize }}s (threshold: 30s)"

      - alert: VerySlowAPIResponses
        expr: |
          histogram_quantile(0.95,
            rate(bot_api_call_duration_bucket[5m])
          ) > 60
        for: 2m
        labels:
          severity: critical
          category: performance
        annotations:
          summary: "API response times are critically slow"
          description: "P95 latency: {{ $value | humanize }}s (threshold: 60s)"

      - alert: ToolExecutionSlow
        expr: |
          histogram_quantile(0.95,
            rate(bot_tool_execution_duration_bucket[5m])
          ) > 10
        for: 5m
        labels:
          severity: warning
          category: performance
        annotations:
          summary: "Tool execution is slow"
          description: "P95 tool execution time: {{ $value | humanize }}s"

      - alert: HighTokenUsage
        expr: rate(bot_tokens_used[5m]) > 100000
        for: 5m
        labels:
          severity: warning
          category: performance
        annotations:
          summary: "Token usage is very high"
          description: "Token rate: {{ $value | humanize }} tokens/sec"

  - name: bot_availability_alerts
    interval: 30s
    rules:
      - alert: NoAPICallsRecent
        expr: rate(bot_api_calls_total[10m]) == 0
        for: 10m
        labels:
          severity: info
          category: availability
        annotations:
          summary: "No bot API calls in last 10 minutes"
          description: "Bot may be idle or experiencing issues"

      - alert: LowSuccessRate
        expr: |
          (
            rate(bot_api_calls_total[5m]) -
            rate(bot_errors_total[5m])
          ) / rate(bot_api_calls_total[5m]) < 0.95
        for: 5m
        labels:
          severity: warning
          category: availability
        annotations:
          summary: "Bot success rate is low"
          description: "Success rate: {{ $value | humanizePercentage }}"
```

**2. Update `prometheus.yml` to load alerts:**

```yaml
global:
  scrape_interval: 15s

rule_files:
  - 'prometheus-alerts.yml'

alerting:
  alertmanagers:
    - static_configs:
        - targets: ['alertmanager:9093']

scrape_configs:
  - job_name: 'otel-collector'
    static_configs:
      - targets: ['otel-collector:8889']
```

**3. Set up Alertmanager (optional but recommended):**

Add to your `docker-compose.yml`:

```yaml
  alertmanager:
    image: prom/alertmanager:latest
    ports:
      - "9093:9093"
    volumes:
      - ./alertmanager.yml:/etc/alertmanager/alertmanager.yml
    command:
      - '--config.file=/etc/alertmanager/alertmanager.yml'
```

**4. Create `alertmanager.yml`:**

```yaml
global:
  resolve_timeout: 5m

route:
  group_by: ['alertname', 'category']
  group_wait: 10s
  group_interval: 10s
  repeat_interval: 12h
  receiver: 'default'
  routes:
    - match:
        severity: critical
      receiver: 'critical'
      continue: true
    - match:
        category: cost
      receiver: 'cost-alerts'

receivers:
  - name: 'default'
    webhook_configs:
      - url: 'http://your-webhook-endpoint'

  - name: 'critical'
    pagerduty_configs:
      - service_key: 'YOUR_PAGERDUTY_KEY'
    email_configs:
      - to: 'oncall@example.com'

  - name: 'cost-alerts'
    slack_configs:
      - api_url: 'YOUR_SLACK_WEBHOOK'
        channel: '#bot-costs'
        title: 'Bot Cost Alert'
        text: '{{ range .Alerts }}{{ .Annotations.description }}{{ end }}'
```

#### Alert Severity Levels

**Critical** (Immediate action required):

- Cost rate > $0.50/min
- Error rate > 1.0/sec
- P95 latency > 60s
- Success rate < 90%

**Warning** (Investigation needed):

- Cost rate > $0.10/min
- Daily budget exceeded
- Error rate > 0.1/sec
- P95 latency > 30s
- Success rate < 95%

**Info** (Awareness only):

- No recent API calls
- Unusual patterns detected

#### Grafana Alerting

Grafana also supports alerting directly from dashboards:

**1. Create alert in Grafana panel:**

- Edit a panel (e.g., "API Call Duration")
- Go to Alert tab
- Click "Create Alert"
- Set conditions:

  ```
  WHEN avg() OF query(A, 5m, now) IS ABOVE 30
  ```

- Configure notifications

**2. Set up notification channels:**

- Go to Alerting → Notification channels
- Add channels: Email, Slack, PagerDuty, etc.
- Test notifications

**3. Example Grafana alert for cost:**

```json
{
  "alert": {
    "name": "High Bot Costs",
    "conditions": [
      {
        "evaluator": {
          "params": [0.10],
          "type": "gt"
        },
        "operator": {
          "type": "and"
        },
        "query": {
          "params": ["A", "5m", "now"]
        },
        "reducer": {
          "params": [],
          "type": "avg"
        },
        "type": "query"
      }
    ],
    "executionErrorState": "alerting",
    "frequency": "1m",
    "handler": 1,
    "message": "Bot API costs are exceeding $0.10/min",
    "name": "High Bot Costs",
    "noDataState": "no_data",
    "notifications": [
      {"uid": "slack-channel"}
    ]
  }
}
```

#### Alert Best Practices

**1. Tune thresholds based on your usage:**

- Start with conservative thresholds
- Monitor false positive rate
- Adjust based on actual patterns
- Document threshold rationale

**2. Use appropriate time windows:**

- Short windows (2-5m) for critical alerts
- Longer windows (5-15m) for warnings
- Consider business hours vs. off-hours

**3. Implement alert fatigue prevention:**

- Group related alerts
- Use appropriate repeat intervals
- Implement alert dependencies
- Auto-resolve when conditions clear

**4. Test your alerts:**

```bash
# Simulate high cost rate
for i in {1..100}; do
  python -c "from bots import AnthropicBot; bot = AnthropicBot(); bot.respond('test')"
done

# Check if alert fires
curl http://localhost:9090/api/v1/alerts
```

**5. Document alert response procedures:**

- What does each alert mean?
- Who should respond?
- What are the troubleshooting steps?
- When to escalate?

#### Cost Alert Examples

**Alert on specific model costs:**

```yaml
- alert: ExpensiveModelOveruse
  expr: |
    sum by (model) (rate(bot_cost_total_usd{model=~".*opus.*|gpt-4.*"}[5m])) * 60 > 0.05
  for: 5m
  annotations:
    summary: "Expensive model {{ $labels.model }} is being overused"
    description: "Cost rate: ${{ $value | humanize }}/min"
```

**Alert on cost per API call:**

```yaml
- alert: HighCostPerCall
  expr: |
    sum(rate(bot_cost_total_usd[5m])) / sum(rate(bot_api_calls_total{status="success"}[5m])) > 0.50
  for: 5m
  annotations:
    summary: "Cost per API call is high"
    description: "Average cost: ${{ $value | humanize }} per call"
```

**Alert on unexpected provider costs:**

```yaml
- alert: UnexpectedProviderCosts
  expr: |
    sum by (provider) (rate(bot_cost_total_usd[5m])) >
    (avg_over_time(sum by (provider) (rate(bot_cost_total_usd[5m]))[1h:5m]) * 2)
  for: 5m
  annotations:
    summary: "{{ $labels.provider }} costs are 2x normal"
    description: "Investigate usage patterns for {{ $labels.provider }}"
```

#### Integration with Incident Management

**PagerDuty Integration:**

```yaml
receivers:
  - name: 'pagerduty'
    pagerduty_configs:
      - service_key: 'YOUR_SERVICE_KEY'
        severity: '{{ .CommonLabels.severity }}'
        description: '{{ .CommonAnnotations.summary }}'
        details:
          firing: '{{ .Alerts.Firing | len }}'
          resolved: '{{ .Alerts.Resolved | len }}'
```

**Slack Integration:**

```yaml
receivers:
  - name: 'slack'
    slack_configs:
      - api_url: 'YOUR_WEBHOOK_URL'
        channel: '#bot-alerts'
        title: '{{ .CommonAnnotations.summary }}'
        text: |
          {{ range .Alerts }}
          *Alert:* {{ .Labels.alertname }}
          *Severity:* {{ .Labels.severity }}
          *Description:* {{ .Annotations.description }}
          {{ end }}
        color: '{{ if eq .Status "firing" }}danger{{ else }}good{{ end }}'
```

**Email Integration:**

```yaml
receivers:
  - name: 'email'
    email_configs:
      - to: 'team@example.com'
        from: 'alerts@example.com'
        smarthost: 'smtp.gmail.com:587'
        auth_username: 'alerts@example.com'
        auth_password: 'YOUR_APP_PASSWORD'
        headers:
          Subject: '[{{ .Status | toUpper }}] {{ .CommonAnnotations.summary }}'
```

---

## Cloud Provider Integration

Most hosted backends accept OTLP. Use the OTLP exporter and set the endpoint and headers that the provider gives you. The OTLP exporter package reads the standard `OTEL_EXPORTER_OTLP_*` variables itself.

### New Relic

```bash
pip install opentelemetry-exporter-otlp-proto-grpc

export BOTS_OTEL_EXPORTER=otlp
export BOTS_OTEL_METRICS_EXPORTER=otlp
export OTEL_EXPORTER_OTLP_ENDPOINT=https://otlp.nr-data.net:4317
export OTEL_EXPORTER_OTLP_HEADERS="api-key=YOUR_LICENSE_KEY"
```

### Datadog, AWS X-Ray, Google Cloud

Run the provider's agent or an OpenTelemetry Collector that accepts OTLP (the Datadog Agent, the AWS Distro for OpenTelemetry Collector, or a collector with the Google Cloud exporter), then point the bot at it:

```bash
export BOTS_OTEL_EXPORTER=otlp
export BOTS_OTEL_METRICS_EXPORTER=otlp
export OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4317
```

The agent or collector adds the provider's credentials and converts the trace format. The framework does not set a custom ID generator, so send X-Ray traces through the collector, not through an in-process X-Ray exporter.

### Using your application's own tracer provider

If your application installs its own global tracer provider (`trace.set_tracer_provider(...)`) before it imports `bots`, bots uses that provider: bot spans go to your exporters, and bots does not replace or remove your provider. If you then call `setup_tracing(config)`, `setup_tracing(exporter=...)` or `configure_exporter(...)`, bot spans go to a separate provider with that setup, and your global provider still serves the rest of your application.

### Custom exporters

To use any other OpenTelemetry span exporter in the same process, pass it to `configure_exporter`:

```python
from bots.observability.tracing import configure_exporter

from my_backend import MySpanExporter  # any opentelemetry SpanExporter

configure_exporter(exporter=MySpanExporter())
```

`setup_tracing(exporter=MySpanExporter())` does the same. Both can be called at any time, also after `import bots` and after bots exist: spans that start after the call go to the new exporter. Each call replaces the previous setup and shuts the old tracer provider down, which also shuts down its exporter. If you pass the same exporter object again, it is kept running. `configure_exporter("otlp", endpoint="http://collector:4317")` switches between the built-in exporters in the same way.

A custom exporter is attached with a `SimpleSpanProcessor`, which exports each span when it ends. To batch spans, or to keep the configured exporter and add a second one, add a processor to the active provider instead:

```python
from opentelemetry import trace
from opentelemetry.sdk.trace.export import BatchSpanProcessor

import bots  # initializes tracing

trace.get_tracer_provider().add_span_processor(BatchSpanProcessor(MySpanExporter()))
```

All of this works only while tracing is enabled (`OTEL_SDK_DISABLED` is not `true`).

For metrics, pass your own reader with `configure_metrics`. You can call it at any time:

```python
from bots.observability import metrics

metrics.configure_metrics(reader=my_metric_reader)  # any opentelemetry MetricReader
```

`configure_metrics` replaces the reader and keeps the session totals (`get_total_tokens`, `get_total_cost` and the per-bot totals). The metrics module uses a `MeterProvider` of its own and never installs it as the OpenTelemetry global meter provider, so your application's own global provider, and any other instrumentation that uses it, is not affected. `reset_metrics()` is for tests: it also clears the totals.

---

## Environment Variables Reference

Set these before Python starts.

### Read by the framework

| Variable | Default | Description |
|----------|---------|-------------|
| `OTEL_SDK_DISABLED` | `false` | `true` disables tracing and OpenTelemetry metrics. `BOTS_OTEL_METRICS_ENABLED=true` does not override it. |
| `BOTS_OTEL_EXPORTER` | `none` | Trace exporter: `console`, `otlp` or `none` |
| `BOTS_OTEL_METRICS_ENABLED` | follows tracing | `false` turns metrics off while tracing stays on. `true` has no effect when `OTEL_SDK_DISABLED=true`. |
| `BOTS_OTEL_METRICS_EXPORTER` | `none` | Metrics exporter: `console`, `otlp` or `none` |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | exporter default (`http://localhost:4317`) | OTLP endpoint for traces and metrics |
| `OTEL_SERVICE_NAME` | `bots` | Service name on traces and metrics |
| `BOTS_ENABLE_TRACING` | `true` | `false` (or `0`, `no`, `off`): bots created without `enable_tracing` are not traced. A bot created with `enable_tracing=True` is still traced. |

Any other exporter value, such as `jaeger` or `prometheus`, logs a warning that names the supported values, and nothing is exported. `OTEL_EXPORTER_JAEGER_ENDPOINT` is read but not used.

### Read by the OpenTelemetry SDK and exporters

| Variable | Default | Description |
|----------|---------|-------------|
| `OTEL_EXPORTER_OTLP_HEADERS` | - | Custom headers for OTLP |
| `OTEL_EXPORTER_OTLP_TIMEOUT` | `10` | Timeout in seconds |
| `OTEL_TRACES_SAMPLER` | `parentbased_always_on` | Sampling strategy |
| `OTEL_TRACES_SAMPLER_ARG` | - | Argument for the sampler, such as a ratio |
| `OTEL_BSP_*` | - | Batch span processor settings (OTLP traces) |

---

## Troubleshooting

### No traces appearing

**Check that tracing is enabled:**

```python
from bots.observability.tracing import is_tracing_enabled
print(f"Tracing enabled: {is_tracing_enabled()}")
```

**Check the exporter setting.** The default is `none`.

```bash
env | grep OTEL
```

**Check when the variables were set.** They must be in the environment before `bots` is imported. `os.environ[...] = ...` after the import has no effect on the exporter; call `configure_exporter(...)` to change it at run time (see [Custom exporters](#custom-exporters)).

**Check `BOTS_ENABLE_TRACING`.** If it is `false`, only bots created with `enable_tracing=True` are traced.

**Check the log for an "Unsupported trace exporter" warning.** A misspelled or unsupported `BOTS_OTEL_EXPORTER` value exports nothing.

**In the CLI,** console span export is always off. Use OTLP there.

**Check exporter connectivity:**

```bash
docker ps | grep otel
echo $OTEL_EXPORTER_OTLP_ENDPOINT
```

### Spans are printed to the console although the exporter is `otlp`

`opentelemetry-exporter-otlp-proto-grpc` is not installed, so the framework fell back to the console exporter. Install the package.

### Metrics not recording

**Verify metrics are enabled:**

```python
from bots.observability.metrics import is_metrics_enabled
print(f"Metrics enabled: {is_metrics_enabled()}")
```

**Check the metrics exporter.** `BOTS_OTEL_METRICS_EXPORTER` defaults to `none`. With `otlp`, metrics are sent once per minute, so a short script can exit before the first export.

**Check the installed packages:**

```bash
pip list | grep opentelemetry
```

Expected: `opentelemetry-api`, `opentelemetry-sdk`, and `opentelemetry-exporter-otlp-proto-grpc` for OTLP.

### Metric names do not match the queries

The collector's Prometheus exporter appends unit suffixes by default (`bot_api_call_duration_seconds_bucket`). Set `translation_strategy: UnderscoreEscapingWithoutSuffixes` in the collector config, as shown above. Collector v0.154.0 and later ignore the older `add_metric_suffixes: false` setting; if your config still uses it, that is the cause. On a collector too old to know `translation_strategy`, use `add_metric_suffixes: false`.

### High overhead

**Reduce the sampling rate:**

```bash
export OTEL_TRACES_SAMPLER=traceidratio
export OTEL_TRACES_SAMPLER_ARG=0.1  # Sample 10%
```

**Tune batch processing (OTLP traces):**

```bash
export OTEL_BSP_MAX_QUEUE_SIZE=2048
export OTEL_BSP_SCHEDULE_DELAY=5000
```

**Disable observability:**

```bash
export OTEL_SDK_DISABLED=true
```

or, for one bot, `AnthropicBot(enable_tracing=False)`. This turns off all spans of that bot, tool spans included. Metrics are still recorded.

---

## Best Practices

### Development

- ✅ Use the console exporter for quick debugging of a script
- ✅ Test with small workloads first

### Staging

- ✅ Use OTLP with a local collector
- ✅ Set up Jaeger for trace visualization
- ✅ Configure sampling (50-100%)

### Production

- ✅ Use OTLP with a managed collector
- ✅ Configure appropriate sampling (1-10%)
- ✅ Set up alerting on key metrics
- ✅ Monitor costs with dashboards

---

## Next Steps

- [Cost Tracking Guide](COST_TRACKING.md) - Track and reduce costs
- [Callbacks Guide](CALLBACKS.md) - Progress indicators and custom hooks
- [Dashboard Guide](DASHBOARDS.md) - Metric list, queries and Grafana dashboards

---

**Last Updated**: December 2026
