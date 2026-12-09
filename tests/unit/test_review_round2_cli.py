"""Regression tests for the second CodeRabbit round on PR 271 (CLI, decorators, interrupts, example)."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

import bots.dev.decorators as decorators
from bots.dev.decorators import log_errors
from bots.utils.interrupt_handler import InterruptibleOperation

REPO = Path(__file__).resolve().parents[2]


# --- log_errors: explicit failure status only, arguments opt-in ---------------------------


@pytest.fixture
def log_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(decorators, "__file__", str(tmp_path / "decorators.py"))
    return tmp_path


def _log_text(log_dir):
    path = log_dir / "error_log.txt"
    return path.read_text(encoding="utf-8") if path.exists() else ""


def test_output_starting_with_error_is_not_logged(log_dir):
    @log_errors
    def run(command):
        return "Error: this line is ordinary command output"

    run("Write-Output 'Error: ...'")
    assert _log_text(log_dir) == ""


def test_tool_failed_is_logged_without_arguments_by_default(log_dir):
    @log_errors
    def run(command):
        return "Tool Failed: boom"

    run("secret-command --token abc")
    text = _log_text(log_dir)
    assert "boom" in text
    assert "secret-command" not in text and "Arguments:" not in text


def test_arguments_logged_when_caller_opts_in(log_dir):
    @log_errors(log_arguments=True)
    def run(command):
        raise ValueError("bad")

    with pytest.raises(ValueError):
        run("my-command")
    text = _log_text(log_dir)
    assert "bad" in text and "my-command" in text


def test_write_failure_does_not_print_the_entry(monkeypatch, capsys):
    monkeypatch.setattr(decorators, "__file__", str(Path("Z:/definitely/missing/dir/decorators.py")))

    def broken_open(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr("builtins.open", broken_open)
    decorators._log_error_to_file("run", "Tool Failed: out", ("raw-command",), None)
    err = capsys.readouterr().err
    assert "disk full" in err
    assert "raw-command" not in err and "Tool Failed: out" not in err


# --- InterruptibleOperation forwards a tool's Ctrl+C -------------------------------------


def test_worker_keyboard_interrupt_is_reraised_in_caller():
    def tool():
        raise KeyboardInterrupt()

    with pytest.raises(KeyboardInterrupt):
        InterruptibleOperation(check_interval=0.01).run(tool)


def test_worker_result_and_exceptions_unchanged():
    op = InterruptibleOperation(check_interval=0.01)
    assert op.run(lambda: 42) == 42
    with pytest.raises(ValueError):
        op.run(lambda: (_ for _ in ()).throw(ValueError("x")))


# --- BotSession: chat errors are displayed even when a command follows -------------------


def _session_with_failing_chat(monkeypatch):
    from bots.dev.bot_session import BotSession

    session = BotSession.__new__(BotSession)
    session.last_command_response = ""
    session._chat_notices = []
    session.last_user_message = None
    session.context = SimpleNamespace(
        bot_instance=SimpleNamespace(conversation=None),
        config=SimpleNamespace(auto_backup=False, auto_stash=False, auto_restore_on_error=False, verbose=False),
        conversation_backup=None,
        has_backup=lambda: False,
    )
    session.commands = {"/help": lambda bot, ctx, args: "HELP TEXT"}

    def failing_chain(bot, prompts, callback=None):
        raise RuntimeError("provider down")

    import bots.dev.bot_session as bot_session_module

    monkeypatch.setattr(bot_session_module.fp, "chain", failing_chain)
    session.context.callbacks = SimpleNamespace(get_standard_callback=lambda: None)
    return session


def test_chat_error_shown_with_command_output(monkeypatch):
    session = _session_with_failing_chat(monkeypatch)
    session.input("hello /help")
    assert "Chat error: provider down" in session.last_command_response
    assert "HELP TEXT" in session.last_command_response


def test_chat_error_shown_for_plain_chat(monkeypatch):
    session = _session_with_failing_chat(monkeypatch)
    session.input("hello")
    assert "Chat error: provider down" in session.last_command_response


# --- /auto: the first continuation uses the first response's tokens ----------------------


def _auto_context(threshold):
    from bots.dev.cli import CLIContext

    context = CLIContext()
    context.config.remove_context_threshold = threshold
    context.config.auto_mode_reduce_context_prompt = "TRIM"
    context.config.auto_mode_neutral_prompt = "GO ON"
    context.last_message_metrics = {"input_tokens": 600, "cached_tokens": 0}  # previous request
    return context


def _run_auto(monkeypatch, context, per_response_metrics, tool_rounds):
    """Run CommandHandler.auto against a fake bot; return the prompts it sent."""
    import bots.dev.cli as cli
    import bots.observability.metrics as metrics

    sent = []
    queue = list(per_response_metrics)
    state = {"rounds": tool_rounds}

    class FakeBot:
        def __init__(self):
            self.conversation = object()
            self.tool_handler = SimpleNamespace(requests=["call"])

        def respond(self, prompt):
            sent.append(prompt)
            state["rounds"] -= 1
            if state["rounds"] < 0:
                self.tool_handler.requests = []
            return "reply"

    def get_and_clear():
        return queue.pop(0) if queue else {"input_tokens": 0, "cached_tokens": 0}

    monkeypatch.setattr(metrics, "get_and_clear_last_metrics", get_and_clear)
    monkeypatch.setattr(cli, "setup_raw_mode", lambda: None)
    monkeypatch.setattr(cli, "restore_terminal", lambda settings: None)
    monkeypatch.setattr(cli, "check_for_interrupt", lambda: False)
    monkeypatch.setattr(cli, "pretty", lambda *a, **k: None)
    monkeypatch.setattr(cli, "display_metrics", lambda *a, **k: None)
    context.callbacks = SimpleNamespace(get_standard_callback=lambda: None)

    cli.SystemHandler().auto(FakeBot(), context, [])
    return sent


def test_first_continuation_uses_first_auto_response_tokens(monkeypatch):
    context = _auto_context(threshold=1000)
    first = {"input_tokens": 200, "cached_tokens": 1000}  # 1,200 incl. cache reads
    sent = _run_auto(monkeypatch, context, [first], tool_rounds=1)
    assert sent[:2] == ["ok", "TRIM"]


def test_stale_high_snapshot_does_not_trigger_trim(monkeypatch):
    context = _auto_context(threshold=1000)
    context.last_message_metrics = {"input_tokens": 1200, "cached_tokens": 0}
    first = {"input_tokens": 600, "cached_tokens": 0}
    sent = _run_auto(monkeypatch, context, [first], tool_rounds=1)
    assert sent[:2] == ["ok", "GO ON"]
    assert context.context_reduction_cooldown == 0


def test_cooldown_starts_only_when_trim_is_sent(monkeypatch):
    context = _auto_context(threshold=1000)
    high = {"input_tokens": 2000, "cached_tokens": 0}
    sent = _run_auto(monkeypatch, context, [high, high, high], tool_rounds=3)
    # Trim once, then the cooldown holds it off for the following turns.
    assert sent == ["ok", "TRIM", "GO ON", "GO ON"]


# --- examples/logging_frontend.py: tools are logged when respond() fails afterwards -------


def _load_example():
    spec = importlib.util.spec_from_file_location("logging_frontend_example", REPO / "examples" / "logging_frontend.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _RecordingFrontend:
    def __init__(self, inputs):
        self.inputs = list(inputs)
        self.events = []

    def get_user_input(self, prompt):
        if not self.inputs:
            raise EOFError
        return self.inputs.pop(0)

    def display_system(self, text):
        self.events.append(("system", text))

    def display_error(self, text):
        self.events.append(("error", text))

    def display_tool_call(self, name, args):
        self.events.append(("call", name))

    def display_tool_result(self, name, result):
        self.events.append(("result", result))

    def display_message(self, role, text):
        self.events.append(("message", text))


class _FakeHandler:
    def __init__(self):
        self.requests, self.results = [], []

    def get_requests(self):
        return self.requests

    def get_results(self):
        return self.results

    def tool_name_and_input(self, request):
        return request["name"], {}


def test_tools_logged_when_respond_fails_after_running_them():
    example = _load_example()
    handler = _FakeHandler()

    class Bot:
        tool_handler = handler

        def respond(self, text):
            handler.requests = [{"name": "add"}]
            handler.results = [{"content": "5"}]
            raise RuntimeError("autosave failed")

    frontend = _RecordingFrontend(["add 2 and 3"])
    example.run_logged_session(Bot(), frontend)
    assert ("call", "add") in frontend.events and ("result", "5") in frontend.events
    assert ("error", "autosave failed") in frontend.events


def test_previous_turn_tools_not_replayed_on_early_failure():
    example = _load_example()
    handler = _FakeHandler()
    turns = {"n": 0}

    class Bot:
        tool_handler = handler

        def respond(self, text):
            turns["n"] += 1
            if turns["n"] == 1:
                handler.requests = [{"name": "add"}]
                handler.results = [{"content": "5"}]
                return "done"
            raise RuntimeError("API down")  # fails before any tool runs

    frontend = _RecordingFrontend(["first", "second"])
    example.run_logged_session(Bot(), frontend)
    assert frontend.events.count(("call", "add")) == 1
