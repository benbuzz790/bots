"""bots.flows.batch: requests, splitting, results, resuming and batch_branch, against a fake client."""

import copy
import json
from types import SimpleNamespace
from unittest.mock import Mock

import anthropic
import pytest
from anthropic.types import Message
from anthropic.types.messages import MessageBatchIndividualResponse

from bots.flows import batch
from bots.flows.batch import BatchJob, BatchRequest, BatchSubmitError, batch_branch, submit_batch
from bots.foundation.anthropic_bots import AnthropicBot
from bots.foundation.base import Engines
from bots.observability.callbacks import BotCallbacks
from bots.observability.cost_calculator import calculate_cost

try:
    import httpx2 as httpx  # the anthropic SDK's HTTP library from 2.0
except ImportError:
    import httpx

USAGE = {"input_tokens": 1000, "output_tokens": 100, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}


def _message(content, usage=None, stop_reason="end_turn"):
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-5-5",
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": usage or USAGE,
    }


def _succeeded(content, **kwargs):
    return {"type": "succeeded", "message": _message(content, **kwargs)}


def _errored(kind="invalid_request_error", message="bad"):
    return {"type": "errored", "error": {"type": "error", "error": {"type": kind, "message": message}}}


class FakeBatches:
    """client.messages.batches: answers each request with reply(params), in reverse order."""

    def __init__(self):
        self.created = []
        self.reply = lambda params: _succeeded("re: " + params["messages"][-1]["content"][-1]["text"])
        self.create_errors = []
        self.retrieve_errors = []
        self.polls_until_done = 0
        self.canceled = []

    def create(self, requests):
        if self.create_errors:
            error = self.create_errors.pop(0)
            if error:
                raise error
        self.created.append(copy.deepcopy(list(requests)))
        return SimpleNamespace(id=f"msgbatch_{len(self.created) - 1}")

    def _size(self, batch_id):
        return len(self.created[int(batch_id.rsplit("_", 1)[1])])

    def retrieve(self, batch_id):
        if self.retrieve_errors:
            raise self.retrieve_errors.pop(0)
        ended = self.polls_until_done <= 0
        self.polls_until_done -= 1
        counts = dict(processing=0, succeeded=0, errored=0, canceled=0, expired=0)
        counts["succeeded" if ended else "processing"] = self._size(batch_id)
        return SimpleNamespace(
            id=batch_id, processing_status="ended" if ended else "in_progress", request_counts=SimpleNamespace(**counts)
        )

    def results(self, batch_id):
        for item in reversed(self.created[int(batch_id.rsplit("_", 1)[1])]):
            outcome = self.reply(item["params"])
            if outcome is not None:
                yield MessageBatchIndividualResponse.model_validate({"custom_id": item["custom_id"], "result": outcome})

    def cancel(self, batch_id):
        self.canceled.append(batch_id)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    fake = Mock()
    fake.with_options.return_value = fake
    fake.messages.batches = FakeBatches()
    monkeypatch.setattr(anthropic, "Anthropic", Mock(return_value=fake))
    monkeypatch.setattr(batch.time, "sleep", Mock())
    return fake


@pytest.fixture
def batches(client):
    return client.messages.batches


def _make_bot(**kwargs):
    kwargs.setdefault("model_engine", Engines("claude-opus-5-5"))
    return AnthropicBot(api_key="test-key", autosave=False, **kwargs)


def _add_lookup(bot):
    def lookup(name: str) -> str:
        """Look up a name.

        Args:
            name: The name to look up
        """
        return "found " + name

    bot.add_tools(lookup)


def _status_error(cls, status):
    request = httpx.Request("POST", "https://api.anthropic.com")
    error = cls.__new__(cls)
    Exception.__init__(error, f"status {status}")
    error.status_code = status
    error.request = request
    return error


def _breakpoints(params):
    blocks = [block for message in params["messages"] for block in message["content"]]
    return [block["cache_control"] for block in blocks + params.get("tools", []) if "cache_control" in block]


# --- Building requests ---


@pytest.mark.parametrize("cache", ["auto", "off"])
@pytest.mark.parametrize("engine", ["claude-opus-5-5", "claude-sonnet-4-6"])
def test_batch_body_equals_the_direct_body(client, batches, cache, engine):
    bot = _make_bot(model_engine=Engines(engine), cache=cache, effort="low", thinking={"type": "adaptive"})
    bot.set_system_message("Be brief.")
    _add_lookup(bot)
    sent = []

    def create(**kwargs):
        sent.append(copy.deepcopy(kwargs))
        if len(sent) == 1:  # leaves a pending tool result for the next message
            return Message.model_validate(
                _message([{"type": "tool_use", "id": "t1", "name": "lookup", "input": {"name": "x"}}], stop_reason="tool_use")
            )
        return Message.model_validate(_message("ok"))

    client.messages.create.side_effect = create
    bot.respond("First")
    submit_batch([BatchRequest(bot, "Second")])
    bot.respond("Second")
    assert batches.created[0][0]["params"] == sent[1]


def test_submitting_leaves_the_bot_unchanged(client, batches):
    client.messages.create.return_value = Message.model_validate(
        _message([{"type": "tool_use", "id": "t1", "name": "lookup", "input": {"name": "x"}}])
    )
    bot = _make_bot()
    _add_lookup(bot)
    bot.respond("First")
    node, pending = bot.conversation, list(bot.conversation.pending_results)
    assert pending
    submit_batch([BatchRequest(bot, "a"), BatchRequest(bot, "b")])
    assert bot.conversation is node and node.replies == [] and node.pending_results == pending
    for item in batches.created[0]:  # every branch answers the tool call
        assert item["params"]["messages"][-1]["content"][0]["tool_use_id"] == "t1"


@pytest.mark.parametrize("cache", ["auto", "off"])
def test_cache_prefix_is_the_only_breakpoint(batches, cache):
    client_bot = _make_bot(cache=cache)
    _add_lookup(client_bot)
    submit_batch([BatchRequest(client_bot, "Question", cache_prefix="Shared docs"), BatchRequest(client_bot, "Plain")])
    first, second = (item["params"] for item in batches.created[0])
    assert first["messages"][-1]["content"] == [
        {"type": "text", "text": "Shared docs", "cache_control": {"type": "ephemeral", "ttl": "1h"}},
        {"type": "text", "text": "Question"},
    ]
    assert _breakpoints(first) == [{"type": "ephemeral", "ttl": "1h"}]
    assert bool(_breakpoints(second)) == (cache == "auto")


def test_custom_ids(batches):
    bot = _make_bot()
    submit_batch([BatchRequest(bot, "a"), BatchRequest(bot, "b", custom_id="request-0")])
    ids = [item["custom_id"] for item in batches.created[0]]
    assert ids[1] == "request-0" and len(set(ids)) == 2
    with pytest.raises(ValueError, match="unique"):
        submit_batch([BatchRequest(bot, "a", custom_id="x"), BatchRequest(bot, "b", custom_id="x")])
    for bad in ("", "a b", "x" * 65, "x\n"):
        with pytest.raises(ValueError, match="custom_id"):
            submit_batch([BatchRequest(bot, "a", custom_id=bad)])


def test_generated_custom_ids_stay_within_the_limit(batches):
    bot = _make_bot()
    given = ["request-0" + "-x" * k for k in range(28)] + ["request-0-1"]
    submit_batch([BatchRequest(bot, "a")] + [BatchRequest(bot, "b", custom_id=custom_id) for custom_id in given])
    ids = [item["custom_id"] for item in batches.created[0]]
    assert len(set(ids)) == 30 and max(map(len, ids)) <= 64


def test_a_bot_without_a_key_counts_as_using_the_environment_key(batches, monkeypatch):
    explicit, keyless = _make_bot(), _make_bot()
    keyless.api_key = None
    requests = [BatchRequest(explicit, "a"), BatchRequest(keyless, "b")]
    submit_batch(requests)  # both are "test-key"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "environment-key")
    with pytest.raises(ValueError, match="different API keys"):
        submit_batch(requests)
    assert len(batches.created) == 1


def test_bad_submissions_are_refused_before_anything_is_sent(batches):
    bot = _make_bot()
    other = AnthropicBot(api_key="other-key", model_engine=Engines("claude-opus-5-5"), autosave=False)
    with pytest.raises(ValueError, match="No requests"):
        submit_batch([])
    with pytest.raises(ValueError, match="must contain text"):
        submit_batch([BatchRequest(bot, "fine"), BatchRequest(bot, " ")])
    with pytest.raises(ValueError, match="cache_prefix"):
        submit_batch([BatchRequest(bot, "fine", cache_prefix=" ")])
    with pytest.raises(TypeError, match="AnthropicBot"):
        submit_batch([BatchRequest(SimpleNamespace(api_key="test-key"), "a")])
    with pytest.raises(ValueError, match="different API keys"):
        submit_batch([BatchRequest(bot, "a"), BatchRequest(other, "b")])
    assert batches.created == []


# --- Splitting and submitting ---


def test_splits_at_the_request_limit_and_keeps_order(batches, monkeypatch):
    monkeypatch.setattr(batch, "MAX_BATCH_REQUESTS", 2)
    bot = _make_bot()
    job = submit_batch([BatchRequest(bot, f"p{i}") for i in range(5)])
    assert [len(created) for created in batches.created] == [2, 2, 1]
    assert job.batch_ids == ["msgbatch_0", "msgbatch_1", "msgbatch_2"]
    assert [result.text for result in job.wait().results()] == [f"re: p{i}" for i in range(5)]
    assert job.status()["succeeded"] == 5


def test_splits_at_the_size_limit(batches, monkeypatch):
    monkeypatch.setattr(batch, "MAX_BATCH_BYTES", 5000)
    bot = _make_bot()
    submit_batch([BatchRequest(bot, "é" * 300) for _ in range(6)])
    assert len(batches.created) > 1
    for created in batches.created:
        assert len(json.dumps({"requests": created}, ensure_ascii=False).encode()) <= 5000
    with pytest.raises(ValueError, match="over the limit"):
        submit_batch([BatchRequest(bot, "x" * 6000)])


def test_submission_retries_only_clear_refusals(client, batches):
    bot = _make_bot()
    batches.create_errors = [_status_error(anthropic.RateLimitError, 429)]
    submit_batch([BatchRequest(bot, "a")])
    assert len(batches.created) == 1
    client.with_options.assert_called_with(max_retries=0)
    # The batch may exist after a 500 or a lost connection: sending again could pay twice.
    batches.create_errors = [_status_error(anthropic.InternalServerError, 500)]
    with pytest.raises(anthropic.InternalServerError):
        submit_batch([BatchRequest(bot, "a")])
    assert len(batches.created) == 1


def test_partly_submitted_job_is_handed_back(batches, monkeypatch):
    monkeypatch.setattr(batch, "MAX_BATCH_REQUESTS", 1)
    batches.create_errors = [None, _status_error(anthropic.BadRequestError, 400)]
    bot = _make_bot()
    with pytest.raises(BatchSubmitError) as caught:
        submit_batch([BatchRequest(bot, "a"), BatchRequest(bot, "b")])
    assert caught.value.job.batch_ids == ["msgbatch_0"]
    assert [result.text for result in caught.value.job.wait().results()] == ["re: a"]


def test_interrupted_submission_hands_over_the_accepted_batches(batches, monkeypatch, caplog):
    monkeypatch.setattr(batch, "MAX_BATCH_REQUESTS", 1)
    batches.create_errors = [None, KeyboardInterrupt()]
    bot = _make_bot()
    with pytest.raises(KeyboardInterrupt) as caught:
        submit_batch([BatchRequest(bot, "a"), BatchRequest(bot, "b")])
    assert caught.value.job.batch_ids == ["msgbatch_0"]
    assert any(r.levelname == "ERROR" and "msgbatch_0" in r.getMessage() for r in caplog.records)


# --- Waiting, results, resuming ---


def test_every_outcome_is_reported_in_request_order(batches):
    outcomes = {
        "ok": _succeeded("fine", stop_reason="max_tokens"),
        "bad": _errored(),
        "late": {"type": "expired"},
        "stop": {"type": "canceled"},
        "lost": None,
    }
    batches.reply = lambda params: outcomes[params["messages"][-1]["content"][-1]["text"]]
    bot = _make_bot()
    results = submit_batch([BatchRequest(bot, name, custom_id=name) for name in outcomes]).results()
    assert [result.custom_id for result in results] == list(outcomes)
    assert [result.error for result in results] == [
        None,
        "errored: invalid_request_error: bad",
        "expired",
        "canceled",
        "missing",
    ]
    assert results[0].text == "fine" and results[0].stop_reason == "max_tokens" and results[0].usage == USAGE
    assert all(result.text is None and result.cost == 0 for result in results[1:])


def test_wait_polls_through_transient_errors_and_times_out(batches):
    job = submit_batch([BatchRequest(_make_bot(), "a")])
    with pytest.raises(RuntimeError, match="still running"):
        batches.polls_until_done = 1
        job.results()
    batches.polls_until_done = 2
    batches.retrieve_errors = [_status_error(anthropic.InternalServerError, 529)]
    assert job.wait() is job
    late = submit_batch([BatchRequest(_make_bot(), "a")])
    batches.polls_until_done = 10**9
    with pytest.raises(TimeoutError, match=late.batch_ids[0]):
        late.wait(timeout=0)
    batches.retrieve_errors = [_status_error(anthropic.AuthenticationError, 401)]
    with pytest.raises(anthropic.AuthenticationError):
        late.wait()


def test_wait_timeout_limits_each_status_request(client, batches):
    job = submit_batch([BatchRequest(_make_bot(), "a")])
    client.with_options.reset_mock()
    batches.polls_until_done = 1
    job.wait()
    client.with_options.assert_not_called()  # no timeout: the client's own settings
    late = submit_batch([BatchRequest(_make_bot(), "a")])
    late.wait(timeout=5)
    options = client.with_options.call_args.kwargs
    assert options["max_retries"] == 0 and 1 <= options["timeout"] <= 5


def test_results_download_restarts_after_a_dropped_connection(batches, monkeypatch):
    job = submit_batch([BatchRequest(_make_bot(), text) for text in "ab"])
    download, calls = batches.results, []

    def flaky(batch_id):
        calls.append(batch_id)
        for item in download(batch_id):
            yield item
            if len(calls) == 1:
                raise httpx.ReadError("connection lost")

    monkeypatch.setattr(batches, "results", flaky)
    assert [result.text for result in job.results()] == ["re: a", "re: b"]
    assert len(calls) == 2


def test_job_resumes_from_a_file_without_the_key(batches, tmp_path):
    path = str(tmp_path / "job.json")
    submit_batch([BatchRequest(_make_bot(), "a", custom_id="one")]).save(path)
    with open(path, encoding="utf-8") as f:
        assert "test-key" not in f.read()
    loaded = BatchJob.load(path, api_key="second-key")
    (result,) = loaded.wait().results()
    assert (result.custom_id, result.text) == ("one", "re: a")
    assert result.cost > 0
    assert anthropic.Anthropic.call_args.kwargs["api_key"] == "second-key"


def test_cancel_skips_batches_that_ended(batches):
    job = submit_batch([BatchRequest(_make_bot(), "a")])
    batches.polls_until_done = 1
    job.cancel()
    assert batches.canceled == job.batch_ids
    job.wait().cancel()
    assert batches.canceled == job.batch_ids


def test_cost_has_the_batch_discount_and_cache_prices(batches):
    usage = dict(
        USAGE,
        cache_creation_input_tokens=1_000_000,
        cache_read_input_tokens=1_000_000,
        cache_creation={"ephemeral_1h_input_tokens": 1_000_000, "ephemeral_5m_input_tokens": 0},
    )
    batches.reply = lambda params: _succeeded("x", usage=usage)
    (result,) = submit_batch([BatchRequest(_make_bot(), "a")]).results()
    # Opus 5.5 per million: input $4, output $20, 1-hour write $8, cache read $0.20; then half.
    assert result.cost == pytest.approx((0.004 + 0.002 + 8 + 0.20) / 2)


def test_one_hour_cache_writes_cost_more_than_five_minute_ones():
    args = dict(provider="anthropic", model="claude-opus-5-5", input_tokens=0, output_tokens=0)
    assert calculate_cost(**args, cache_creation_tokens=1_000_000) == pytest.approx(5)
    assert calculate_cost(**args, cache_creation_tokens=1_000_000, cache_creation_1h_tokens=400_000) == pytest.approx(6.2)


# --- batch_branch ---


def test_batch_branch_adds_replies_like_par_branch(client, batches):
    client.messages.create.return_value = Message.model_validate(_message("ready"))
    bot = _make_bot()
    bot.respond("Context")
    start = bot.conversation
    batches.reply = lambda params: (
        _errored() if params["messages"][-1]["content"][-1]["text"] == "bad" else _succeeded("done")
    )
    responses, nodes = batch_branch(bot, ["one", "bad", "two"], poll=1)
    assert responses == ["done", None, "done"]
    assert nodes[1] is None
    assert bot.conversation is start and bot.autosave is False
    assert [node.content for node in start.replies] == ["one", "two"]
    assert nodes[0].parent is start.replies[0] and nodes[0].parent.parent is start
    assert client.messages.create.call_count == 1  # nothing but "Context" went out directly


def test_batch_branch_runs_tools_and_reports_metrics_and_callbacks(client, batches):
    events = []

    class Recorder(BotCallbacks):
        def on_api_call_complete(self, metadata=None):
            events.append(metadata["metrics"]["cost"])

    bot = _make_bot(callbacks=Recorder())
    _add_lookup(bot)
    call = {"type": "tool_use", "id": "t1", "name": "lookup", "input": {"name": "x"}}
    batches.reply = lambda params: _succeeded([call], stop_reason="tool_use")
    (response,), (node,) = batch_branch(bot, ["go"])
    assert response == "~"
    assert node.tool_calls[0]["name"] == "lookup"
    assert "found x" in str(node.pending_results)
    assert events == [pytest.approx((0.004 + 0.002) / 2)]
    # The branch can go on: the next request answers the tool call.
    client.messages.create.return_value = Message.model_validate(_message("thanks"))
    bot.conversation = node
    bot.respond("Continue")
    assert client.messages.create.call_args.kwargs["messages"][-1]["content"][0]["type"] == "tool_result"


def test_batch_branch_calls_back_for_each_branch_that_succeeded(batches):
    calls = []

    def callback(responses, nodes):
        calls.append((responses, nodes))
        raise ValueError("a failing callback must not lose the branch")

    batches.reply = lambda params: (
        _errored() if params["messages"][-1]["content"][-1]["text"] == "bad" else _succeeded("done")
    )
    responses, nodes = batch_branch(_make_bot(), ["one", "bad", "two"], callback=callback)
    assert responses == ["done", None, "done"]
    assert calls == [(["done"], [nodes[0]]), (["done"], [nodes[2]])]


def test_batch_branch_refuses_unknown_options_before_paying(batches):
    with pytest.raises(TypeError):
        batch_branch(_make_bot(), ["one"], polling=1)
    assert batches.created == []


@pytest.mark.parametrize("error", [KeyboardInterrupt(), _status_error(anthropic.AuthenticationError, 401)])
def test_batch_branch_hands_over_the_job_when_it_stops_waiting(batches, error):
    batches.retrieve_errors = [error]
    with pytest.raises(type(error)) as caught:
        batch_branch(_make_bot(), ["one"])
    assert [result.text for result in caught.value.job.wait().results()] == ["re: one"]


def test_batch_branch_links_the_first_exchange_when_a_tool_makes_the_bot_respond(client, batches):
    def ask_again(_bot=None) -> str:
        """Make the bot respond to another prompt."""
        return _bot.respond("nested")

    bot = _make_bot()
    bot.add_tools(ask_again)
    start = bot.conversation
    call = {"type": "tool_use", "id": "t1", "name": "ask_again", "input": {}}
    batches.reply = lambda params: _succeeded([{"type": "text", "text": "first"}, call], stop_reason="tool_use")
    client.messages.create.return_value = Message.model_validate(_message("nested reply"))
    (response,), (node,) = batch_branch(bot, ["go"])
    assert client.messages.create.call_count == 1  # the tool did respond
    assert response == node.content == "first"
    assert [reply.content for reply in start.replies] == ["go"]
    assert node.parent is start.replies[0] and node.parent.parent is start


def test_results_list_tool_calls_without_running_them(batches):
    call = {"type": "tool_use", "id": "t1", "name": "lookup", "input": {"name": "x"}}
    batches.reply = lambda params: _succeeded([call])
    (result,) = submit_batch([BatchRequest(_make_bot(), "a")]).results()
    assert result.text == ""
    assert result.tool_calls == [{"id": "t1", "name": "lookup", "input": {"name": "x"}}]


def test_batch_branch_without_prompts_sends_nothing(batches):
    assert batch_branch(_make_bot(), []) == ([], [])
    assert batches.created == []
