"""Regression tests for review comments on PR 271.

- Bot copies (branch_self, subagent) dropped list/dict globals that JSON can't
  write, so copied tools raised NameError. Only disk saves should drop them.
- Loading a save put the cursor on the last-reply leaf, so after a subagent graft
  the loaded bot continued inside the subagent branch instead of the main thread.
- ID-less Gemini calls with the same name and output got identical result records,
  which ConversationNode merged, so one functionResponse was lost.

- Ctrl+C results must land on the node holding the tool calls, even when a tool
  (e.g. branch_self) has moved bot.conversation.
- GeminiBot copies and loads must not need a Gemini key in the environment.

No network, no credentials: Gemini keys are removed from the environment and the
client is replaced with a scripted fake.
"""

import copy
import importlib.util
import json
import sys
import textwrap

import pytest
from google.genai import types

from bots.foundation.base import Bot
from bots.foundation.gemini_bots import GeminiBot


@pytest.fixture(autouse=True)
def _no_gemini_env_key(monkeypatch):
    """CI has no Gemini key; run every test here the same way."""
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)


def _bot(enable_tracing: bool = False) -> GeminiBot:
    return GeminiBot(api_key="test-key", autosave=False, enable_tracing=enable_tracing)


# --- copies keep non-JSON container globals -------------------------------------


def test_deepcopy_keeps_container_globals_json_cannot_write(tmp_path):
    module_path = tmp_path / "review_lookup_tool.py"
    module_path.write_text(textwrap.dedent('''
            LOOKUPS = [{1, 2}]


            def lookup() -> str:
                """Return the lookup table."""
                return str(sorted(LOOKUPS[0]))
            '''))
    spec = importlib.util.spec_from_file_location("review_lookup_tool", module_path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["review_lookup_tool"] = module
    try:
        spec.loader.exec_module(module)
        bot = _bot()
        bot.add_tools(module.lookup)

        copied = copy.deepcopy(bot)
        assert copied.tool_handler.function_map["lookup"]() == "[1, 2]"

        # A disk save of the same bot must still work, and the tool must survive it.
        saved = bot.save(str(tmp_path / "lookup.bot"))
        loaded = Bot.load(saved, api_key="test-key")
        assert loaded.tool_handler.function_map["lookup"]() == "[1, 2]"
    finally:
        sys.modules.pop("review_lookup_tool", None)


# --- the cursor survives save/load ----------------------------------------------


def _bot_with_grafted_branch() -> GeminiBot:
    """Main thread: user -> assistant (tool call). A subagent branch hangs below the
    assistant node, but the cursor stays on that assistant node."""
    bot = _bot()
    node = bot.conversation._add_reply(role="user", content="main question")
    calling = node._add_reply(role="assistant", content="calling subagent")
    calling._add_tool_calls([{"name": "subagent", "args": {}, "id": "call_1"}])
    sub_user = calling._add_reply(role="user", content="Task 1/1: sub task")
    sub_user._add_reply(role="assistant", content="sub answer")
    bot.conversation = calling
    return bot


def test_load_restores_cursor_not_last_leaf(tmp_path):
    bot = _bot_with_grafted_branch()
    path = bot.save(str(tmp_path / "graft.bot"))

    loaded = Bot.load(path, api_key="test-key")
    assert loaded.conversation.content == "calling subagent"
    assert loaded.conversation.replies, "subagent branch should stay attached"
    assert not hasattr(loaded, "conversation_cursor")


def test_load_without_cursor_falls_back_to_last_leaf(tmp_path):
    bot = _bot_with_grafted_branch()
    path = bot.save(str(tmp_path / "old.bot"))
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    data.pop("conversation_cursor")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f)

    loaded = Bot.load(path, api_key="test-key")
    assert loaded.conversation.content == "sub answer"


def test_load_with_bad_cursor_falls_back_to_last_leaf(tmp_path):
    bot = _bot_with_grafted_branch()
    path = bot.save(str(tmp_path / "bad.bot"))
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    data["conversation_cursor"] = [0, 7, 3]
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f)

    loaded = Bot.load(path, api_key="test-key")
    assert loaded.conversation.content == "sub answer"


def test_deepcopy_keeps_cursor():
    bot = _bot_with_grafted_branch()
    copied = copy.deepcopy(bot)
    assert copied.conversation.content == "calling subagent"


# --- Gemini keeps one result per ID-less call -----------------------------------


def same() -> str:
    """Always return the same text."""
    return "ok"


class _FakeModels:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def generate_content(self, model, contents, config):
        self.requests.append(contents)
        return self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]


class _FakeClient:
    def __init__(self, responses):
        self.models = _FakeModels(responses)


def test_gemini_idless_identical_calls_keep_both_results():
    two_calls = types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(function_call=types.FunctionCall(name="same", args={})),
                        types.Part(function_call=types.FunctionCall(name="same", args={})),
                    ],
                )
            )
        ]
    )
    done = types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(role="model", parts=[types.Part(text="done")]))]
    )
    bot = _bot()
    bot.add_tools(same)
    bot.mailbox.client = _FakeClient([two_calls, done])

    assert bot.respond("go") == "done"

    tool_node = bot.conversation.parent
    assert len(tool_node.tool_calls) == 2
    assert len(tool_node.tool_results) == 2

    follow_up = bot.mailbox.client.models.requests[1]
    response_parts = [
        part for message in follow_up for part in message["parts"] if isinstance(part, dict) and "functionResponse" in part
    ]
    assert len(response_parts) == 2
    # The local bookkeeping ID never goes to Gemini.
    for message in follow_up:
        for part in message["parts"]:
            if isinstance(part, dict) and "functionCall" in part:
                assert "id" not in part["functionCall"]
            if isinstance(part, dict) and "functionResponse" in part:
                assert "id" not in part["functionResponse"]


# --- Ctrl+C during a tool batch -------------------------------------------------

import bots.foundation.base as base_module  # noqa: E402

RAN: list = []


def first() -> str:
    """First tool."""
    RAN.append("first")
    return "first done"


def second() -> str:
    """Second tool: the user presses Ctrl+C."""
    RAN.append("second")
    raise KeyboardInterrupt


def third() -> str:
    """Third tool: must not run."""
    RAN.append("third")
    return "third done"


def _three_calls() -> types.GenerateContentResponse:
    return types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(function_call=types.FunctionCall(name="first", args={})),
                        types.Part(function_call=types.FunctionCall(name="second", args={})),
                        types.Part(function_call=types.FunctionCall(name="third", args={})),
                    ],
                )
            )
        ]
    )


def _results_by_name(node):
    return {r["functionResponse"]["name"]: r["functionResponse"]["response"] for r in node.tool_results}


@pytest.mark.parametrize("tracing", [False, True])
@pytest.mark.parametrize("path", ["cvsn_respond", "gemini_rounds"])
def test_ctrl_c_stores_finished_and_cancelled_results(monkeypatch, tracing, path):
    if tracing and base_module.tracer is None:
        pytest.skip("OpenTelemetry tracer not available")
    monkeypatch.setattr(base_module, "TRACING_AVAILABLE", tracing)
    RAN.clear()
    # The tracing flag drives both ToolHandler.exec_requests (TRACING_AVAILABLE) and
    # Bot._cvsn_respond (the bot's own tracing gate), so both branches of each are covered.
    bot = _bot(enable_tracing=tracing)
    assert bot._tracing_enabled is tracing
    bot.add_tools(first, second, third)
    bot.mailbox.client = _FakeClient([_three_calls()])
    if path == "cvsn_respond":
        # Leave the tool calls to Bot._cvsn_respond instead of Gemini's own rounds.
        monkeypatch.setattr(bot.mailbox, "process_response", lambda response, bot: ("~", "assistant", {}))

    with pytest.raises(KeyboardInterrupt):
        bot.respond("go")

    assert RAN == ["first", "second"]
    node = bot.conversation
    assert len(node.tool_calls) == 3
    results = _results_by_name(node)
    assert set(results) == {"first", "second", "third"}
    assert "first done" in json.dumps(results["first"])
    assert "Cancelled by user (Ctrl+C)" in json.dumps(results["second"])
    assert "Cancelled by user (Ctrl+C)" in json.dumps(results["third"])


def test_ctrl_c_results_go_to_the_calling_node_when_a_tool_moved_the_cursor(monkeypatch):
    """branch_self moves bot.conversation while it runs; Ctrl+C can leave it moved."""

    def mover(_bot=None) -> str:
        """Move the cursor to a temporary user node, then get interrupted."""
        _bot.conversation = _bot.conversation._add_reply(role="user", content="temporary branch")
        raise KeyboardInterrupt

    bot = _bot()
    bot.add_tools(mover)
    bot.mailbox.client = _FakeClient(
        [
            types.GenerateContentResponse(
                candidates=[
                    types.Candidate(
                        content=types.Content(
                            role="model", parts=[types.Part(function_call=types.FunctionCall(name="mover", args={}))]
                        )
                    )
                ]
            )
        ]
    )

    with pytest.raises(KeyboardInterrupt):
        bot.respond("go")

    calling = bot.conversation.parent
    assert bot.conversation.content == "temporary branch"
    assert len(calling.tool_calls) == 1
    assert len(calling.tool_results) == 1
    assert "Cancelled by user (Ctrl+C)" in json.dumps(calling.tool_results[0])
    assert not bot.conversation.tool_results


# --- GeminiBot copies and loads need no key in the environment -------------------


def test_deepcopy_without_env_key_uses_the_bots_key_at_send_time():
    copied = copy.deepcopy(_bot())
    assert copied.mailbox.client is None
    copied.mailbox._ensure_client(copied)
    assert copied.mailbox.api_key == "test-key"
    assert copied.mailbox.client is not None


def test_load_with_explicit_key_without_env_key(tmp_path):
    path = _bot().save(str(tmp_path / "plain.bot"))
    loaded = Bot.load(path, api_key="test-key")
    loaded.mailbox._ensure_client(loaded)
    assert loaded.mailbox.api_key == "test-key"


def test_send_without_any_key_raises():
    bot = copy.deepcopy(_bot())
    bot.api_key = None
    with pytest.raises(ValueError, match="API key not provided"):
        bot.mailbox._ensure_client(bot)
