"""Issue #205: the CLI's "metrics" block was sometimes repeated, sometimes absent.

The CLI read the process-wide last-metrics slot (get_and_clear_last_metrics) in three
places. In a chat, the verbose callback displayed the metrics *before* the session
stored the new ones, so it showed the previous message's numbers (repeated), and on the
first message it cleared the slot so the next one found zeros (absent). The CLI now
shows the displayed bot's own ``bot.last_metrics``, once per API call.
"""

from types import SimpleNamespace

import pytest

import bots.dev.cli as cli
from bots.dev.bot_session import BotSession
from bots.observability import metrics


class FakeBot:
    """Answers with fixed usage per call, recorded like Bot._call_api records it."""

    def __init__(self, usages):
        self.usages = list(usages)
        self.name = "Fake"
        self.conversation = object()
        self.tool_handler = SimpleNamespace(requests=[], clear=lambda: None)

    def respond(self, prompt, role="user"):
        input_tokens = self.usages.pop(0)
        with metrics.capture_call_metrics(owner=self) as captured:
            metrics.record_tokens(input_tokens, 1, "fake", "fake-model")
            metrics.record_cost(0.0, "fake", "fake-model")
            metrics.record_api_call(0.5, "fake", "fake-model")
        self._last_metrics = dict(captured)
        return "reply"

    @property
    def last_metrics(self):
        return dict(self._last_metrics)


@pytest.fixture
def shown(monkeypatch):
    """Collect the per-call token totals the CLI prints in its metrics block."""
    lines = []

    def fake_pretty(text, name=None, *args, **kwargs):
        if name == "metrics":
            lines.append(int(text.strip().splitlines()[0].split(" | ")[0].replace(",", "")))

    monkeypatch.setattr(cli, "pretty", fake_pretty)
    metrics.get_and_clear_last_metrics()  # start from an empty shared slot
    return lines


def _session(bot):
    session = BotSession(auto_initialize=False)
    config = session.context.config
    config.verbose = True
    config.auto_backup = False
    config.auto_stash = False
    session.context.bot_instance = bot
    return session


def test_each_chat_message_shows_its_own_metrics_once(shown):
    bot = FakeBot([100, 200, 300])
    session = _session(bot)
    for text in ("one", "two", "three"):
        session._handle_chat(bot, text)
    # 1 output token per call
    assert shown == [101, 201, 301]
    assert session.context.last_message_metrics["input_tokens"] == 300


def test_another_reader_of_the_shared_slot_does_not_hide_metrics(shown):
    bot = FakeBot([100, 200])
    session = _session(bot)
    session._handle_chat(bot, "one")
    metrics.get_and_clear_last_metrics()  # e.g. a tool or another bot's reader
    session._handle_chat(bot, "two")
    assert shown == [101, 201]


def test_display_twice_for_the_same_call_shows_it_once(shown):
    bot = FakeBot([100])
    context = cli.CLIContext()
    context.config.verbose = True
    bot.respond("hi")
    cli.display_metrics(context, bot)
    cli.display_metrics(context, bot)
    assert shown == [101]


def test_auto_shows_every_response_once(shown, monkeypatch):
    """/auto: the first response (no prompt_while callback) and the last (also passed
    to the final display_metrics) are each shown exactly once."""
    bot = FakeBot([100, 200, 300])
    calls = {"n": 0}
    original = bot.respond

    def respond(prompt, role="user"):
        calls["n"] += 1
        bot.tool_handler.requests = ["call"] if calls["n"] < 3 else []
        return original(prompt, role)

    bot.respond = respond
    session = _session(bot)
    monkeypatch.setattr(cli, "setup_raw_mode", lambda: None)
    monkeypatch.setattr(cli, "restore_terminal", lambda settings: None)
    monkeypatch.setattr(cli, "check_for_interrupt", lambda: False)
    cli.SystemHandler().auto(bot, session.context, [])
    assert shown == [101, 201, 301]


def test_par_branch_shows_metrics_of_each_branch_copy(shown, monkeypatch):
    """/fp par_branch: each branch responds on a copy of the bot, so the metrics to show
    are the copy's, not those of context.bot_instance (which made no call)."""
    import bots.flows.functional_prompts as fp

    original = FakeBot([])
    original.autosave = False
    original.conversation = SimpleNamespace(parent=None, replies=[])
    usages = iter([100, 200])

    def load_copy(temp_file, source_bot):
        copy = FakeBot([next(usages)])
        copy.conversation = SimpleNamespace(parent=None, replies=[])
        base_respond = copy.respond

        def respond(prompt, role="user"):
            reply = base_respond(prompt, role)
            copy.conversation = SimpleNamespace(parent=SimpleNamespace(parent=None))
            return reply

        copy.respond = respond
        return copy

    monkeypatch.setattr(fp, "_save_temp_copy", lambda bot: "unused.bot")
    monkeypatch.setattr(fp, "_load_temp_copy", load_copy)
    monkeypatch.setattr(fp, "_cleanup_temp_copy", lambda *args: None)

    session = _session(original)
    callback = session.context.callbacks.get_standard_callback()
    fp.par_branch(original, ["a", "b"], callback=callback)
    assert sorted(shown) == [101, 201]
