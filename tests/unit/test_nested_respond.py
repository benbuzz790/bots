"""A tool that makes its own bot respond must not disturb the turn it runs in.

The bot's cursor has to end on the turn's own reply, with the tool's result where the
provider needs it, and par_branch must link the whole branch. No network: send_message is
replaced by a fake that rejects what the real APIs reject.
"""

import json
from types import SimpleNamespace

import pytest
from google import genai
from google.genai import types

from bots.flows import functional_prompts as fp
from bots.foundation.anthropic_bots import AnthropicBot, AnthropicMailbox
from bots.foundation.base import Engines
from bots.foundation.gemini_bots import GeminiBot, GeminiMailbox
from bots.foundation.openai_bots import ChatGPT_Bot, OpenAIMailbox
from bots.tools.self_tools import branch_self


def ask_again(_bot=None) -> str:
    """Make the bot respond to another prompt."""
    return "heard: " + _bot.respond("nested")


def plain(_bot=None) -> str:
    """Do nothing much."""
    return "plain result"


def _script(prompt):
    """(text, tool names) the fake model answers a prompt with."""
    if prompt.startswith("use "):
        return "using", prompt[4:].split("+")
    return "re: " + prompt, []


class _Provider:
    """One fake provider; sent holds the messages of every accepted request."""

    count = 0

    def new_id(self):
        self.count += 1
        return f"call_{self.count}"


class _Anthropic(_Provider):
    mailbox = AnthropicMailbox

    def bot(self):
        return AnthropicBot(api_key="k", model_engine=Engines.CLAUDE45_HAIKU, autosave=False, enable_tracing=False)

    def answer(self, bot):
        messages = bot.conversation._build_messages()
        open_calls = set()
        for message in messages:
            results = [b["tool_use_id"] for b in message["content"] if b["type"] == "tool_result"]
            assert sorted(results) == sorted(open_calls), "400: tool_use and tool_result blocks do not match"
            open_calls = {b["id"] for b in message["content"] if b["type"] == "tool_use"}
        assert not open_calls and messages[-1]["role"] == "user"
        text, tools = _script(messages[-1]["content"][-1]["text"])
        blocks = [SimpleNamespace(type="text", text=text)]
        blocks += [SimpleNamespace(type="tool_use", id=self.new_id(), name=n, input={}) for n in tools]
        return messages, SimpleNamespace(content=blocks, role="assistant", stop_reason="end_turn")


class _OpenAI(_Provider):
    mailbox = OpenAIMailbox

    def bot(self):
        return ChatGPT_Bot(api_key="k", model_engine=Engines.GPT41, autosave=False, enable_tracing=False)

    def answer(self, bot):
        messages = bot.conversation._build_messages()
        open_calls = []
        for message in messages:
            if message["role"] == "tool":
                assert message["tool_call_id"] in open_calls, "400: tool message without a call"
                open_calls.remove(message["tool_call_id"])
                continue
            assert not open_calls, "400: tool_calls without a tool message"
            open_calls = [c["id"] for c in message.get("tool_calls") or []]
        assert not open_calls
        text, tools = ("done", []) if messages[-1]["role"] == "tool" else _script(messages[-1]["content"])
        calls = [
            SimpleNamespace(id=self.new_id(), type="function", function=SimpleNamespace(name=n, arguments="{}")) for n in tools
        ]
        message = SimpleNamespace(content=text, role="assistant", tool_calls=calls or None)
        return messages, SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None)


class _Gemini(_Provider):
    mailbox = GeminiMailbox

    def bot(self):
        return GeminiBot(api_key="k", autosave=False, enable_tracing=False)

    def answer(self, bot):
        messages = bot.conversation._build_messages()
        dumped = [json.loads(json.dumps(m, default=lambda p: p.model_dump(mode="json", by_alias=True))) for m in messages]
        waiting = 0
        for message in dumped:
            results = sum(1 for p in message["parts"] if p.get("functionResponse"))
            assert results == waiting, "400: function calls and responses do not match"
            waiting = sum(1 for p in message["parts"] if p.get("functionCall"))
        assert not waiting
        last = dumped[-1]["parts"][-1]
        text, tools = ("done", []) if last.get("functionResponse") else _script(last["text"])
        parts = [types.Part(text=text)]
        parts += [types.Part(function_call=types.FunctionCall(id=self.new_id(), name=n, args={})) for n in tools]
        content = types.Content(role="model", parts=parts)
        return messages, types.GenerateContentResponse(candidates=[types.Candidate(content=content)])


class _GeminiWithoutIds(_Gemini):
    """Gemini often sends function calls that have no id."""

    def new_id(self):
        return None


@pytest.fixture(
    params=[_Anthropic, _OpenAI, _Gemini, _GeminiWithoutIds], ids=["anthropic", "openai", "gemini", "gemini_no_ids"]
)
def api(request, monkeypatch):
    return _install(request.param(), monkeypatch)


@pytest.fixture
def anthropic_api(monkeypatch):
    return _install(_Anthropic(), monkeypatch)


def _install(provider, monkeypatch):
    for key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.setenv(key, "k")
    monkeypatch.setattr(genai, "Client", lambda **kwargs: None)  # slow to build, and never used here
    provider.sent = []

    def send_message(self, bot, *args, **kwargs):
        messages, response = provider.answer(bot)
        provider.sent.append(messages)
        return response

    monkeypatch.setattr(provider.mailbox, "send_message", send_message)
    return provider


def _final(api):
    """The reply that ends a turn with a tool call: only Anthropic bots stop at the call."""
    return "using" if isinstance(api, _Anthropic) else "done"


def _path(node):
    """User prompts from the root down to node."""
    prompts = []
    while node is not None:
        if node.role == "user":
            prompts.insert(0, node.content)
        node = node.parent
    return prompts


def _check_links(node):
    for reply in node.replies:
        assert reply.parent is node
        _check_links(reply)


def test_cursor_and_result_stay_on_the_turn(api):
    bot = api.bot()
    bot.add_tools(ask_again)
    assert bot.respond("use ask_again") == _final(api)
    assert bot.conversation.content == _final(api)
    assert _path(bot.conversation) == ["use ask_again"]
    bot.respond("next")  # the fake API raises if the tool result went astray
    assert _path(bot.conversation) == ["use ask_again", "next"]
    assert "heard: re: nested" in str(api.sent[-1])
    assert "not available yet" not in str(api.sent[-1])
    _check_links(bot.conversation._find_root())


def test_nested_exchange_is_kept_as_a_side_branch(api):
    bot = api.bot()
    bot.add_tools(ask_again)
    bot.respond("use ask_again")
    leaves = [_path(leaf) for leaf in _leaves(bot.conversation._find_root())]
    assert ["use ask_again", "nested"] in leaves


def _leaves(node):
    return [leaf for reply in node.replies for leaf in _leaves(reply)] or [node]


def test_other_calls_of_the_same_turn_keep_their_results(api):
    bot = api.bot()
    bot.add_tools(ask_again, plain)
    bot.respond("use plain+ask_again+plain")
    bot.respond("next")
    sent = str(api.sent[-1])
    assert sent.count("plain result") == 2 and "heard: re: nested" in sent


def test_nested_responds_continue_from_each_other(api):
    def ask_twice(_bot=None) -> str:
        """Hold a short conversation."""
        _bot.respond("nested 1")
        return _bot.respond("nested 2")

    bot = api.bot()
    bot.add_tools(ask_twice)
    bot.respond("use ask_twice")
    leaves = [_path(leaf) for leaf in _leaves(bot.conversation._find_root())]
    assert ["use ask_twice", "nested 1", "nested 2"] in leaves
    assert _path(bot.conversation) == ["use ask_twice"]


def test_failed_nested_respond_leaves_the_turn_intact(api, monkeypatch):
    answer = api.answer

    def fail_nested(bot):
        if bot.conversation.content == "nested":
            raise RuntimeError("overloaded")
        return answer(bot)

    monkeypatch.setattr(api, "answer", fail_nested)
    bot = api.bot()
    bot.add_tools(ask_again)
    bot.respond("use ask_again")
    assert _path(bot.conversation) == ["use ask_again"]
    bot.respond("next")
    assert "overloaded" in str(api.sent[-1])


def test_a_tool_may_still_move_the_cursor_on_purpose(anthropic_api):
    def go_to_start(_bot=None) -> str:
        """Move the cursor to the start."""
        _bot.conversation = _bot.conversation._find_root()
        return "moved"

    bot = anthropic_api.bot()
    bot.add_tools(go_to_start)
    bot.respond("use go_to_start")
    assert bot.conversation is bot.conversation._find_root()


def test_loop_goes_on_after_a_nested_respond(anthropic_api):
    bot = anthropic_api.bot()
    bot.add_tools(ask_again)
    responses, nodes = fp.prompt_while(bot, "use ask_again", continue_prompt="ok")
    assert responses == ["using", "re: ok"]
    assert [_path(node)[-1] for node in nodes] == ["use ask_again", "ok"]


@pytest.mark.parametrize("tool", ["ask_again", "plain"])
@pytest.mark.parametrize(
    "flow",
    [
        fp.chain,
        fp.branch,
        fp.par_branch,
        lambda bot, prompts: fp.branch_while(bot, prompts, stop_condition=lambda b: True),
        lambda bot, prompts: fp.par_branch_while(bot, prompts, stop_condition=lambda b: True),
    ],
    ids=["chain", "branch", "par_branch", "branch_while", "par_branch_while"],
)
def test_flows_return_and_link_the_prompted_reply(api, flow, tool):
    bot = api.bot()
    bot.add_tools(ask_again, plain)
    bot.respond("before")
    start = bot.conversation
    (response,), (node,) = flow(bot, [f"use {tool}"])
    assert response == node.content == _final(api)
    assert [reply.content for reply in start.replies] == [f"use {tool}"]
    assert _path(node) == ["before", f"use {tool}"]
    assert node._find_root() is start._find_root()
    _check_links(start)
    bot.conversation = node
    bot.respond("next")


def test_par_branch_while_links_every_round(api):
    bot = api.bot()
    start = bot.conversation
    checks = {}

    def two_rounds(b):
        checks[id(b)] = checks.get(id(b), 0) + 1
        return checks[id(b)] > 1

    _, nodes = fp.par_branch_while(bot, ["a", "b"], stop_condition=two_rounds, continue_prompt="more")
    assert [_path(node) for node in nodes] == [["a", "more"], ["b", "more"]]
    assert sorted(reply.content for reply in start.replies) == ["a", "b"]
    _check_links(start)


def test_a_tool_may_run_par_branch_on_its_own_bot(api):
    def fan_out(_bot=None) -> str:
        """Branch from inside a tool."""
        from bots.flows.functional_prompts import par_branch

        return str(par_branch(_bot, ["one", "two"])[0])

    bot = api.bot()
    bot.add_tools(fan_out)
    bot.respond("use fan_out")
    assert _path(bot.conversation) == ["use fan_out"]
    bot.respond("next")
    assert "re: one" in str(api.sent[-1]) and "re: two" in str(api.sent[-1])


def test_branch_self_with_llm_judge_does_not_break_the_conversation(anthropic_api, monkeypatch):
    """The judge is the bot itself, so branch_self makes it respond while its call is open."""
    answer = anthropic_api.answer

    def with_arguments(bot):
        messages, response = answer(bot)
        for block in response.content:
            if block.type == "tool_use":
                block.input = {"self_prompts": "['red', 'blue']", "recombine": "llm_judge"}
        return messages, response

    monkeypatch.setattr(anthropic_api, "answer", with_arguments)
    bot = anthropic_api.bot()
    bot.add_tools(branch_self)
    bot.respond("use branch_self")
    assert _path(bot.conversation) == ["use branch_self"]
    assert fp.conditions.tool_used(bot)
    bot.respond("next")
    assert "Successfully completed 2/2" in str(anthropic_api.sent[-1])


def test_a_later_branch_gets_the_real_result_not_the_stand_in(api):
    bot = api.bot()
    bot.add_tools(ask_again)
    bot.respond("use ask_again")
    turn = bot.conversation
    for prompt in ("first branch", "second branch"):
        bot.conversation = turn
        bot.respond(prompt)
        assert "heard: re: nested" in str(api.sent[-1])
        assert "not available yet" not in str(api.sent[-1])


def test_unreadable_arguments_become_an_error_result(monkeypatch):
    """OpenAI sends arguments as JSON text, which the model can get wrong."""
    api = _install(_OpenAI(), monkeypatch)
    answer = api.answer

    def break_second_call(bot):
        messages, response = answer(bot)
        for call in (response.choices[0].message.tool_calls or [])[1:]:
            call.function.arguments = "{not json"
        return messages, response

    monkeypatch.setattr(api, "answer", break_second_call)
    bot = api.bot()
    bot.add_tools(ask_again, plain)
    assert bot.respond("use ask_again+plain") == "done"
    sent = str(api.sent[-1])
    assert "heard: re: nested" in sent and "Invalid arguments for a tool call" in sent
    assert "not available yet" not in sent


@pytest.mark.parametrize(
    "flow",
    [fp.par_branch, lambda bot, prompts: fp.par_branch_while(bot, prompts, stop_condition=lambda b: True)],
    ids=["par_branch", "par_branch_while"],
)
def test_parallel_branch_stays_linked_when_a_tool_removes_its_start(anthropic_api, flow):
    def drop_start(_bot=None) -> str:
        """Remove the exchange before this turn, the way remove_context does."""
        calls = _bot.conversation
        prompt = calls.parent
        start = prompt.parent
        above = start.parent
        for kept in [calls, *start.replies[0].replies]:  # the second is a branch from before
            kept.parent = above
            above.replies.append(kept)
        above.replies.remove(start)
        start.replies.clear()
        prompt.replies.clear()
        return "dropped"

    bot = anthropic_api.bot()
    bot.add_tools(drop_start)
    bot.respond("before")
    start = bot.conversation
    bot.respond("older branch")
    bot.conversation = start
    (response,), (node,) = flow(bot, ["use drop_start"])
    assert response == node.content == "using"
    assert node.parent is start.parent
    assert start.parent.replies == [start, node]
    _check_links(start._find_root())
