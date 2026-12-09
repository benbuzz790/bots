"""Observability module for bots framework.
Provides OpenTelemetry-based tracing and metrics collection.
"""

from bots.observability.config import (
    ObservabilityConfig,
    load_config_from_env,
)
from bots.observability.tracing import (
    configure_exporter,
    get_tracer,
)

# Version check for backward compatibility
try:
    from importlib.metadata import version

    _otel_version = version("opentelemetry-api")
except Exception:
    _otel_version = None

__all__ = [
    # Tracing
    "get_tracer",
    "configure_exporter",
    # Config
    "ObservabilityConfig",
    "load_config_from_env",
]
