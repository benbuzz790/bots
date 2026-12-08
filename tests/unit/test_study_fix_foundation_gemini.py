"""Regression tests for Gemini provider bugs found in the Dec 2026 repo study.

- Tools ran twice (once in GeminiMailbox.process_response, again in Bot._cvsn_respond).
- The model's function-call turn was never stored, so the next request had a
  functionResponse with no functionCall before it.
- send_message used an empty GenerateContentConfig (system prompt, max_tokens and
  temperature were ignored).
- Tools ran without `_bot`.

No network: the genai client on the mailbox is replaced with a scripted fake.
"""

from typing import Any, List

from google.genai import types

from bots.foundation.gemini_bots import GeminiBot

CALLS: List[str] = []
SEEN_BOTS: List[Any] = []


def ping(text: str) -> str:
    """Record a call and echo the text."""
    CALLS.append(text)
    return "pong:" + text


def whoami(_bot=None) -> str:
    """Report which bot ran this tool."""
    SEEN_BOTS.append(_bot)
    return "ok"


def _fc_response(name: str, args: dict) -> types.GenerateContentResponse:
    return types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(
                    role="model",
                    parts=[types.Part(function_call=types.FunctionCall(name=name, args=args))],
                )
            )
        ]
    )


def _text_response(text: str) -> types.GenerateContentResponse:
    return types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(role="model", parts=[types.Part(text=text)]))]
    )


class _FakeModels:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def generate_content(self, model, contents, config):
        self.requests.append({"model": model, "contents": contents, "config": config})
        if len(self.responses) > 1:
            return self.responses.pop(0)
        return self.responses[0]


class _FakeClient:
    def __init__(self, responses):
        self.models = _FakeModels(responses)


def _make_bot(responses, *tools) -> GeminiBot:
    CALLS.clear()
    SEEN_BOTS.clear()
    bot = GeminiBot(api_key="test-key", autosave=False, enable_tracing=False, max_tokens=123, temperature=0.7)
    for t in tools:
        bot.add_tools(t)
    bot.mailbox.client = _FakeClient(responses)
    return bot


def _as_dict(part: Any) -> dict:
    if isinstance(part, dict):
        return part
    return part.model_dump(exclude_none=True, by_alias=True)


def test_gemini_tool_runs_once_per_call():
    bot = _make_bot([_fc_response("ping", {"text": "a"}), _text_response("done")], ping)
    reply = bot.respond("go")
    assert CALLS == ["a"], f"tool ran {len(CALLS)} times"
    assert reply == "done"


def test_gemini_function_call_turn_is_sent_back_before_its_response():
    bot = _make_bot([_fc_response("ping", {"text": "a"}), _text_response("done")], ping)
    bot.respond("go")
    second = bot.mailbox.client.models.requests[1]["contents"]
    roles_parts = [(m["role"], [_as_dict(p) for p in m["parts"]]) for m in second]
    call_idx = next(
        i for i, (role, parts) in enumerate(roles_parts) if role == "model" and any("functionCall" in p for p in parts)
    )
    resp_role, resp_parts = roles_parts[call_idx + 1]
    assert resp_role == "user"
    assert any("functionResponse" in p for p in resp_parts)
    assert resp_parts[0]["functionResponse"]["name"] == "ping"


def test_gemini_config_carries_system_prompt_temperature_and_max_tokens():
    bot = _make_bot([_text_response("hi")])
    bot.set_system_message("be terse")
    bot.respond("hello")
    config = bot.mailbox.client.models.requests[0]["config"]
    assert config.system_instruction == "be terse"
    assert config.temperature == 0.7
    assert config.max_output_tokens == 123


def test_gemini_tool_receives_bot_reference():
    bot = _make_bot([_fc_response("whoami", {}), _text_response("done")], whoami)
    bot.respond("go")
    assert SEEN_BOTS == [bot]


def test_gemini_tool_loop_is_bounded():
    bot = _make_bot([_fc_response("ping", {"text": "again"})], ping)
    bot.respond("go")
    # Bounded: the loop stops and the final round's request runs once in the base class.
    assert 1 <= len(CALLS) <= 20


def test_gemini_tool_round_is_json_serializable():
    import json

    bot = _make_bot([_fc_response("ping", {"text": "a"}), _text_response("done")], ping)
    bot.respond("go")
    node = bot.conversation
    while node is not None:
        json.dumps({"calls": node.tool_calls, "results": node.tool_results})
        node = node.parent
