"""
Entry point for the CLI when run as: python -m bots.dev

Console span output is far too verbose for the interactive CLI, so it is turned off
here. Setting BOTS_OTEL_EXPORTER alone is not enough: `python -m bots.dev` imports the
`bots` package (and with it bots.foundation.base, which initializes tracing) before
this module runs. If BOTS_OTEL_EXPORTER=console was set, the console processor is
already installed, so it is removed from the active tracer provider as well.
"""

import os
import sys

# For any tracing that initializes from here on
os.environ["BOTS_OTEL_EXPORTER"] = "none"

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))


def disable_console_span_export() -> int:
    """Remove console span processors from the active tracer provider.

    Returns:
        int: how many processors were removed (0 if tracing isn't initialized).
    """
    from bots.observability import tracing

    provider = tracing._tracer_provider
    multi = getattr(provider, "_active_span_processor", None)
    processors = getattr(multi, "_span_processors", None)
    if processors is None:
        return 0
    try:
        from opentelemetry.sdk.trace.export import ConsoleSpanExporter
    except ImportError:
        return 0
    keep = tuple(p for p in processors if not isinstance(getattr(p, "span_exporter", None), ConsoleSpanExporter))
    removed = len(processors) - len(keep)
    if removed:
        with multi._lock:
            multi._span_processors = keep
    return removed


disable_console_span_export()

from bots.dev.cli import main  # noqa: E402

if __name__ == "__main__":
    main()
