"""
OpenTelemetry tracing setup and utilities.

Provides:
- Tracer initialization with configurable exporters
- Environment-based configuration (OTEL_SDK_DISABLED)
- Helper functions for common tracing patterns
"""

import logging
import os
from typing import Any, Optional

from opentelemetry import trace
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    ConsoleSpanExporter,
    SimpleSpanProcessor,
    SpanExporter,
)

from bots.observability.config import ObservabilityConfig, load_config_from_env

logger = logging.getLogger(__name__)

# Exporter names setup_tracing() can build. Anything else warns and exports nothing.
SUPPORTED_EXPORTERS = ("console", "otlp", "none")

# Global state
_tracer_provider: Optional[TracerProvider] = None
_initialized: bool = False
# Providers that setup_tracing() replaced. They are shut down once the new setup
# exists, so an exporter the new setup reuses can be kept running.
_superseded: list = []

# Attribute set on every tracer provider this module creates. A global provider
# without it belongs to the application.
_BOTS_OWNED = "_bots_owned"


def _global_provider_is_foreign() -> bool:
    """True if the application installed its own global tracer provider."""
    current = getattr(trace, "_TRACER_PROVIDER", None)
    return current is not None and not getattr(current, _BOTS_OWNED, False)


class _LazyTracer:
    """A tracer that looks up the active tracer provider each time it starts a span.

    Modules create their tracer at import time (``tracer = get_tracer(__name__)``). A real
    OpenTelemetry tracer is bound to the provider that existed at that moment, so a later
    setup_tracing()/configure_exporter() would not reach spans from those modules. This
    wrapper resolves the tracer when a span starts, so reconfiguring takes effect.
    """

    def __init__(self, name: str):
        self._name = name

    def _tracer(self) -> trace.Tracer:
        if not _initialized:
            setup_tracing()
        provider = _tracer_provider
        if provider is not None and getattr(trace, "_TRACER_PROVIDER", None) is not provider:
            # A private provider: setup_tracing() was given a config or exporter while
            # the application owned the global provider.
            return provider.get_tracer(self._name)
        # The global provider: ours if we installed it, otherwise the application's.
        return trace.get_tracer(self._name)

    def start_as_current_span(self, *args: Any, **kwargs: Any):
        return self._tracer().start_as_current_span(*args, **kwargs)

    def start_span(self, *args: Any, **kwargs: Any):
        return self._tracer().start_span(*args, **kwargs)

    def __getattr__(self, item: str) -> Any:
        return getattr(self._tracer(), item)


def is_tracing_enabled() -> bool:
    """Check if OpenTelemetry tracing is enabled.

    This function reloads the configuration from environment variables
    to ensure it reflects the current state.

    Returns:
        bool: True if tracing is enabled, False otherwise
    """
    # Reload config from environment to catch any changes
    config = load_config_from_env()
    return config.tracing_enabled


def get_default_tracing_preference() -> bool:
    """Get the default tracing preference from environment.

    Checks BOTS_ENABLE_TRACING environment variable (not OTEL_SDK_DISABLED).
    Bot.__init__ uses this when ``enable_tracing`` is not given: set
    BOTS_ENABLE_TRACING=false to make bots untraced unless they ask for tracing
    with ``enable_tracing=True``. Unset, empty or any value other than
    false/0/no/off means True.

    Returns:
        bool: True if tracing should be enabled by default, False otherwise
    """
    raw = os.getenv("BOTS_ENABLE_TRACING", "true").strip().lower()
    return raw not in ("false", "0", "no", "off")


def setup_tracing(config: Optional[ObservabilityConfig] = None, exporter: Optional[SpanExporter] = ...) -> None:
    """Initialize OpenTelemetry tracing.

    Called with no arguments it initializes once from the environment; further
    no-argument calls are no-ops. Called with a ``config`` or an ``exporter`` it
    always applies them, replacing an earlier setup (importing ``bots`` already
    performs the no-argument setup). Spans started afterwards, including spans
    from bots created earlier, use the new setup. The replaced provider is shut
    down; an exporter object passed again to the new setup keeps running.

    If the application installed its own global tracer provider first, the
    no-argument setup leaves it alone and bot spans go to that provider. A
    ``config`` or ``exporter`` then builds a private provider for bot spans and
    still leaves the application's global provider in place.

    Args:
        config: Optional configuration. If None, uses config from environment.
        exporter: Optional custom exporter. If provided, overrides config.exporter_type.
                 Pass None explicitly to enable tracing without exporting.
                 If not provided (default), uses config.exporter_type.
    """
    global _tracer_provider, _initialized

    explicit = config is not None or exporter is not ...
    if _initialized:
        if not explicit:
            return
        _reset_tracing()

    if config is None:
        config = load_config_from_env()

    if not config.tracing_enabled:
        # Use NoOp tracer provider (zero overhead)
        _initialized = True
        _retire_superseded(keep_exporter=None)
        return

    if not explicit and _global_provider_is_foreign():
        # The application set up tracing before importing bots: use its provider.
        _initialized = True
        _retire_superseded(keep_exporter=None)
        return

    # Create resource with service name
    resource = Resource(attributes={SERVICE_NAME: config.service_name})

    # Create tracer provider
    _tracer_provider = TracerProvider(resource=resource)
    setattr(_tracer_provider, _BOTS_OWNED, True)
    new_exporter = None

    # Configure exporter based on what was provided
    # Use ... (Ellipsis) as sentinel to distinguish "not provided" from "explicitly None"
    if exporter is not ...:
        # Exporter was explicitly provided (could be None or a SpanExporter)
        if exporter is not None:
            # Custom exporter provided - use it
            processor = SimpleSpanProcessor(exporter)
            _tracer_provider.add_span_processor(processor)
            new_exporter = exporter
        # else: exporter is explicitly None, don't add any processor
    elif config.exporter_type == "console":
        # Console exporter for development
        exp = ConsoleSpanExporter()
        processor = SimpleSpanProcessor(exp)
        _tracer_provider.add_span_processor(processor)
    elif config.exporter_type == "otlp":
        # OTLP exporter for production (requires opentelemetry-exporter-otlp)
        try:
            from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter

            exp = OTLPSpanExporter(endpoint=config.otlp_endpoint)
            processor = BatchSpanProcessor(exp)
            _tracer_provider.add_span_processor(processor)
        except ImportError:
            # Fall back to console if OTLP not installed
            exp = ConsoleSpanExporter()
            processor = SimpleSpanProcessor(exp)
            _tracer_provider.add_span_processor(processor)
    elif config.exporter_type == "none":
        # No exporter - tracing is enabled but not exported
        pass
    else:
        # e.g. "jaeger": there is no built-in exporter for it. Say so rather than
        # silently exporting nothing.
        logger.warning(
            "Unsupported trace exporter %r: no spans will be exported. Supported values for "
            "BOTS_OTEL_EXPORTER are %s. For another backend, send OTLP to a collector "
            "(Jaeger accepts OTLP directly) or pass an exporter object to setup_tracing(exporter=...).",
            config.exporter_type,
            ", ".join(SUPPORTED_EXPORTERS),
        )

    # Become the global tracer provider, unless the application already owns it.
    if not _global_provider_is_foreign():
        trace.set_tracer_provider(_tracer_provider)

    _initialized = True
    _retire_superseded(keep_exporter=new_exporter)


def _reset_tracing() -> None:
    """Forget the current setup so the next setup_tracing() builds a new provider.

    The old provider is shut down by the next setup_tracing(), which knows whether
    the new setup reuses one of its exporters.
    """
    global _initialized, _tracer_provider

    old_provider = _tracer_provider
    _initialized = False
    _tracer_provider = None

    # OpenTelemetry allows the global provider to be set only once. Clear that guard,
    # but only if the global provider is ours: never remove the application's.
    current = getattr(trace, "_TRACER_PROVIDER", None)
    if current is None or getattr(current, _BOTS_OWNED, False):
        trace._TRACER_PROVIDER = None
        trace._TRACER_PROVIDER_SET_ONCE = trace.Once()

    if old_provider is not None:
        _superseded.append(old_provider)


def _retire_superseded(keep_exporter: Optional[SpanExporter]) -> None:
    """Shut down replaced providers, keeping any processor that exports to keep_exporter.

    Shutting a processor down also shuts down its exporter. When the new setup was
    given the same exporter object, that processor is flushed and detached instead.
    """
    while _superseded:
        old = _superseded.pop()
        try:
            multi = getattr(old, "_active_span_processor", None)
            processors = getattr(multi, "_span_processors", None)
            if keep_exporter is not None and processors is not None:
                kept = tuple(p for p in processors if getattr(p, "span_exporter", None) is keep_exporter)
                for processor in kept:
                    processor.force_flush()
                multi._span_processors = tuple(p for p in processors if p not in kept)
            old.shutdown()
        except Exception:
            logger.debug("Shutting down a replaced tracer provider failed", exc_info=True)


def get_tracer(name: str) -> trace.Tracer:
    """Get a tracer for the given module.

    The returned tracer resolves the active tracer provider whenever it starts a
    span, so it keeps working after setup_tracing()/configure_exporter() replace
    the provider.

    Args:
        name: Name of the module (typically __name__)

    Returns:
        Tracer: tracer with the OpenTelemetry Tracer interface
    """
    # Ensure tracing is set up
    if not _initialized:
        setup_tracing()

    return _LazyTracer(name)


def configure_exporter(exporter_type: str = None, exporter: SpanExporter = None, **kwargs) -> None:
    """Configure the trace exporter.

    This allows runtime configuration of the exporter. It can be called at any
    time, also after bots exist: spans started after the call use the new exporter.

    Args:
        exporter_type: Type of exporter ('console', 'otlp', 'none')
        exporter: Custom exporter instance (overrides exporter_type)
        **kwargs: Additional arguments for the exporter
    """
    _reset_tracing()

    if exporter is not None:
        # Use custom exporter
        setup_tracing(exporter=exporter)
    else:
        # Create new config
        current_config = load_config_from_env()
        config = ObservabilityConfig(
            tracing_enabled=current_config.tracing_enabled,
            exporter_type=exporter_type or current_config.exporter_type,
            otlp_endpoint=kwargs.get("endpoint", current_config.otlp_endpoint),
            service_name=kwargs.get("service_name", current_config.service_name),
        )

        # Re-initialize with new config
        setup_tracing(config)


# Auto-initialize on import (lazy initialization)
# This ensures tracing is ready when first tracer is requested
# If OTEL_SDK_DISABLED=true, this becomes a no-op
