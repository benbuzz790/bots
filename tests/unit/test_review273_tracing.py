"""PR #273 review fixes to tracing setup.

- If the application installs its own global tracer provider before bots sets up
  tracing, bot spans go to the application's provider, and bots never removes it.
- setup_tracing(config/exporter) shuts the replaced provider down, but keeps an
  exporter object that the new setup reuses.
"""

import pytest

pytest.importorskip("opentelemetry.sdk.trace")

from opentelemetry import trace  # noqa: E402
from opentelemetry.sdk.trace import TracerProvider  # noqa: E402
from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: E402

from bots.observability import tracing  # noqa: E402
from bots.observability.config import ObservabilityConfig  # noqa: E402


def _clear_global_provider():
    trace._TRACER_PROVIDER = None
    trace._TRACER_PROVIDER_SET_ONCE = trace.Once()


@pytest.fixture(autouse=True)
def _fresh_tracing(monkeypatch):
    """Start each test with no tracing set up, and restore the environment's setup after."""
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
    getattr(tracing, "_superseded", []).clear()
    tracing._initialized = False
    tracing._tracer_provider = None
    _clear_global_provider()
    yield
    monkeypatch.undo()
    getattr(tracing, "_superseded", []).clear()
    tracing._initialized = False
    tracing._tracer_provider = None
    _clear_global_provider()
    tracing.setup_tracing()


def _install_application_provider():
    """Install a global provider the way an application would, before bots sets up."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    return provider, exporter


def _emit(name="bot.span"):
    with tracing.get_tracer("review273").start_as_current_span(name):
        pass


def _names(exporter):
    return [span.name for span in exporter.get_finished_spans()]


def _config(exporter_type="none", service_name="review273"):
    return ObservabilityConfig(tracing_enabled=True, exporter_type=exporter_type, service_name=service_name)


# --- an application-installed global provider -----------------------------------


def test_default_setup_uses_the_application_provider():
    provider, app_exporter = _install_application_provider()

    tracing.setup_tracing()
    _emit()

    assert _names(app_exporter) == ["bot.span"]
    assert trace._TRACER_PROVIDER is provider
    assert tracing._tracer_provider is None


def test_explicit_exporter_goes_to_a_private_provider_and_keeps_the_application_provider():
    provider, app_exporter = _install_application_provider()
    mine = InMemorySpanExporter()

    tracing.setup_tracing(exporter=mine)
    _emit()

    assert _names(mine) == ["bot.span"]
    assert _names(app_exporter) == []
    assert trace._TRACER_PROVIDER is provider


def test_reset_never_removes_the_application_provider():
    provider, _ = _install_application_provider()
    tracing.setup_tracing(exporter=InMemorySpanExporter())

    tracing._reset_tracing()

    assert trace._TRACER_PROVIDER is provider


def test_without_an_application_provider_bots_installs_its_own_global_provider():
    mine = InMemorySpanExporter()

    tracing.setup_tracing(exporter=mine)
    _emit()

    assert trace._TRACER_PROVIDER is tracing._tracer_provider
    assert _names(mine) == ["bot.span"]


# --- retiring the replaced provider ---------------------------------------------


def test_replacing_the_setup_shuts_down_the_old_exporter():
    first, second = InMemorySpanExporter(), InMemorySpanExporter()
    tracing.setup_tracing(exporter=first)
    old_provider = tracing._tracer_provider

    tracing.setup_tracing(exporter=second)
    _emit()

    assert first._stopped, "the replaced provider's exporter must be shut down"
    assert _names(second) == ["bot.span"]
    assert tracing._tracer_provider is not old_provider
    assert getattr(tracing, "_superseded", []) == []


def test_replacing_the_setup_with_a_config_shuts_down_the_old_exporter():
    first = InMemorySpanExporter()
    tracing.setup_tracing(exporter=first)

    tracing.setup_tracing(_config("none"))

    assert first._stopped


def test_an_exporter_reused_by_the_new_setup_keeps_working():
    shared = InMemorySpanExporter()
    tracing.setup_tracing(exporter=shared)
    _emit("before")

    tracing.setup_tracing(_config(service_name="second"), exporter=shared)
    _emit("after")

    assert not shared._stopped, "an exporter the new setup uses must not be shut down"
    assert _names(shared) == ["before", "after"]


def test_configure_exporter_twice_with_the_same_exporter_keeps_it_working():
    shared = InMemorySpanExporter()
    tracing.configure_exporter(exporter=shared)
    tracing.configure_exporter(exporter=shared)
    _emit()

    assert not shared._stopped
    assert _names(shared) == ["bot.span"]


def test_disabling_tracing_shuts_down_the_replaced_provider():
    first = InMemorySpanExporter()
    tracing.setup_tracing(exporter=first)

    tracing.setup_tracing(ObservabilityConfig(tracing_enabled=False, exporter_type="none", service_name="off"))

    assert first._stopped
