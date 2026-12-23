"""Claude 5.6: registry entries, and recovery when the API rejects thinking blocks after an edit."""

from types import SimpleNamespace
from unittest.mock import Mock

import anthropic
import pytest

from bots.foundation.anthropic_bots import AnthropicBot
from bots.foundation.models import Model

MISMATCH = "messages.1.content.0: thinking block is bound to a different conversation"


def _bad_request(message):
    return anthropic.BadRequestError(message, response=Mock(status_code=400, headers={}), body=None)


def _reply():
    return SimpleNamespace(content=[SimpleNamespace(type="text", text="ok")], role="assistant")


@pytest.fixture
def client(monkeypatch):
    fake = Mock()
    monkeypatch.setattr(anthropic, "Anthropic", Mock(return_value=fake))
    return fake


def _bot(**kwargs):
    return AnthropicBot(api_key="test-key", model_engine=Model.CLAUDE56_SONNET, autosave=False, **kwargs)


@pytest.mark.parametrize(
    "model, model_id, cost_input, cost_output",
    [(Model.CLAUDE56_SONNET, "claude-sonnet-5-6", 2.0, 10.0), (Model.CLAUDE56_OPUS, "claude-opus-5-6", 4.0, 20.0)],
)
def test_registry_entries(model, model_id, cost_input, cost_output):
    assert model.value == model_id
    assert (model.cost_input, model.cost_output, model.max_tokens) == (cost_input, cost_output, 128_000)
    assert not model.supports_temperature


def test_mismatch_is_resent_with_blocks_dropped_and_stays_on(client):
    client.messages.create.side_effect = [_bad_request(MISMATCH), _reply(), _reply()]
    bot = _bot(thinking={"type": "adaptive", "display": "summarized"})
    assert bot.respond("one") == "ok"
    assert bot.respond("two") == "ok"

    first, resent, later = [call.kwargs for call in client.messages.create.call_args_list]
    assert "extra_headers" not in first and "block_binding" not in first["thinking"]
    for request in (resent, later):
        assert request["thinking"] == {
            "type": "adaptive",
            "display": "summarized",
            "block_binding": {"prefix_mismatch_behavior": "drop_block"},
        }
        assert request["extra_headers"] == {"anthropic-beta": "thinking-binding-controls-2026-08-01"}
    assert bot.thinking == {"type": "adaptive", "display": "summarized"}


def test_recovery_does_not_follow_a_switch_to_another_model(client):
    client.messages.create.side_effect = [_bad_request(MISMATCH)] + [_reply() for _ in range(3)]
    bot = _bot()
    bot.respond("one")
    bot.model_engine = Model.CLAUDE46_SONNET
    bot.respond("two")
    bot.model_engine = Model.CLAUDE56_SONNET
    bot.respond("three")

    other_model, back_again = [call.kwargs for call in client.messages.create.call_args_list[-2:]]
    assert "thinking" not in other_model and "extra_headers" not in other_model
    assert "block_binding" in back_again["thinking"]


def test_other_bad_requests_are_raised_once(client):
    client.messages.create.side_effect = _bad_request("max_tokens: too large")
    with pytest.raises(anthropic.BadRequestError):
        _bot().respond("one")
    assert client.messages.create.call_count == 1


def test_mismatch_with_thinking_off_is_raised(client):
    client.messages.create.side_effect = _bad_request(MISMATCH)
    with pytest.raises(anthropic.BadRequestError):
        _bot(thinking={"type": "disabled"}).respond("one")
    assert client.messages.create.call_count == 1


@pytest.mark.api
def test_edited_system_prompt_works_live():
    bot = AnthropicBot(model_engine=Model.CLAUDE56_SONNET, autosave=False, max_tokens=4000, effort="high")
    bot.respond("How many positive integers below 200 are divisible by 6 or 10 but not 15? Work it out carefully.")
    assert any(b.get("type") == "thinking" for b in bot.conversation.thinking_blocks or []), "no thinking to test with"
    bot.set_system_message("You are terse.")
    assert bot.respond("Reply with the word ready.")
    assert "claude-sonnet-5-6" in bot.mailbox._drop_mismatched_thinking
