"""Regression tests for review comments on PR 271.

- Bot copies (branch_self, subagent) dropped list/dict globals that JSON can't
  write, so copied tools raised NameError. Only disk saves should drop them.
- Loading a save put the cursor on the last-reply leaf, so after a subagent graft
  the loaded bot continued inside the subagent branch instead of the main thread.
- ID-less Gemini calls with the same name and output got identical result records,
  which ConversationNode merged, so one functionResponse was lost.

No network: Gemini's client is replaced with a scripted fake.
"""

import copy
import importlib.util
import json
import sys
import textwrap

from google.genai import types

from bots.foundation.base import Bot
from bots.foundation.gemini_bots import GeminiBot


def _bot() -> GeminiBot:
    return GeminiBot(api_key="test-key", autosave=False, enable_tracing=False)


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

        # Disk saves still drop the set-holding list so save() works.
        saved = bot.save(str(tmp_path / "lookup.bot"))
        with open(saved, encoding="utf-8") as f:
            data = json.load(f)
        for details in data["tool_handler"]["modules"].values():
            assert "LOOKUPS" not in details.get("globals", {})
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

import pytest  # noqa: E402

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
    bot = _bot()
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
