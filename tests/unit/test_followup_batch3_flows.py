"""Batch 3 follow-up fixes in bots/flows/functional_prompts.py.

- par_branch and par_branch_while return response nodes, like branch and branch_while.
- conditions.five_iterations and conditions.no_new_tools_used start from a clean state in
  every loop, so a loop that ended early does not hand leftover state to the next one.
"""

import pytest

from bots.flows import functional_prompts as fp
from bots.testing.mock_bot import MockBot


def _bot() -> MockBot:
    bot = MockBot()
    bot.autosave = False
    bot.set_response_pattern("reply to: {user_input}")
    return bot


# --- node kinds ---------------------------------------------------------------------------


def test_par_branch_returns_response_nodes_like_branch():
    serial_bot, parallel_bot = _bot(), _bot()
    prompts = ["first prompt", "second prompt"]

    serial_responses, serial_nodes = fp.branch(serial_bot, prompts)
    parallel_root = parallel_bot.conversation
    parallel_responses, parallel_nodes = fp.par_branch(parallel_bot, prompts)

    assert [n.role for n in serial_nodes] == ["assistant", "assistant"]
    assert [n.role for n in parallel_nodes] == ["assistant", "assistant"]
    for prompt, response, node in zip(prompts, parallel_responses, parallel_nodes):
        assert node.content == response  # the node holds the response it is paired with
        assert node.parent.content == prompt
        assert node.parent.parent is parallel_root
        assert node.parent in parallel_root.replies


def test_par_branch_while_returns_final_response_nodes_like_branch_while():
    def two_turns():
        seen = {}

        def stop(bot) -> bool:
            seen[id(bot)] = seen.get(id(bot), 0) + 1
            return seen[id(bot)] >= 2

        return stop

    serial_bot, parallel_bot = _bot(), _bot()
    prompts = ["first prompt", "second prompt"]

    _, serial_nodes = fp.branch_while(serial_bot, prompts, stop_condition=two_turns())
    parallel_root = parallel_bot.conversation
    responses, parallel_nodes = fp.par_branch_while(parallel_bot, prompts, stop_condition=two_turns())

    assert [n.role for n in serial_nodes] == ["assistant", "assistant"]
    assert [n.role for n in parallel_nodes] == ["assistant", "assistant"]
    for response, node in zip(responses, parallel_nodes):
        assert node.content == response
        assert not node.replies  # the last node of its branch
        # prompt -> reply -> "ok" -> final reply, attached to the starting node
        assert node.parent.content == "ok"
        assert node.parent.parent.parent.parent is parallel_root


def test_par_branch_callback_gets_the_same_node_kind():
    bot = _bot()
    seen = []

    fp.par_branch(bot, ["only prompt"], callback=lambda responses, nodes: seen.extend(nodes))
    fp.par_branch_while(
        bot, ["another prompt"], stop_condition=lambda b: True, callback=lambda responses, nodes: seen.extend(nodes)
    )

    assert [n.role for n in seen] == ["assistant", "assistant"]


# --- stateful conditions reset per loop ----------------------------------------------------


def _turns(responses) -> int:
    return len(responses)


def test_five_iterations_starts_fresh_after_a_loop_that_stopped_early():
    bot = _bot()
    checks = {"n": 0}

    def five_iterations_but_fail_on_third(b) -> bool:
        checks["n"] += 1
        if checks["n"] == 3:
            raise RuntimeError("loop interrupted")
        return fp.conditions.five_iterations(b)

    # The first loop dies after two counted checks, leaving a count of 2 behind.
    with pytest.raises(RuntimeError, match="loop interrupted"):
        fp.prompt_while(bot, "start", stop_condition=five_iterations_but_fail_on_third)

    responses, _ = fp.prompt_while(bot, "start again", stop_condition=fp.conditions.five_iterations)

    # A full five checks: the first prompt plus four continues. With the stale count it was 3.
    assert _turns(responses) == 5


def test_five_iterations_is_per_step_in_chain_while():
    bot = _bot()
    calls = {"n": 0}

    def stop(b) -> bool:
        calls["n"] += 1
        # Step one is cut short by another reason after two checks.
        if calls["n"] == 2:
            fp.conditions.five_iterations(b)
            return True
        return fp.conditions.five_iterations(b)

    responses, _ = fp.chain_while(bot, ["step one", "step two"], stop_condition=stop)

    # Step one: 2 responses. Step two gets its own five checks: 5 responses.
    assert _turns(responses) == 2 + 5


def test_no_new_tools_used_forgets_the_previous_loop():
    bot = _bot()
    bot._previous_tools = {"view"}  # left over from an earlier loop on this bot
    first_check = []

    def stop(b) -> bool:
        if not first_check:
            first_check.append(hasattr(b, "_previous_tools"))
        return True

    fp.prompt_while(bot, "start", stop_condition=stop)

    assert first_check == [False]


def test_branch_while_resets_between_branches():
    bot = _bot()
    calls = {"n": 0}

    def stop(b) -> bool:
        calls["n"] += 1
        if calls["n"] == 2:  # the first branch ends early, with a count of 2 on the bot
            fp.conditions.five_iterations(b)
            return True
        return fp.conditions.five_iterations(b)

    responses, nodes = fp.branch_while(bot, ["branch one", "branch two"], stop_condition=stop)

    def depth(node):
        count = 0
        while node is not None and node.role in ("assistant", "user") and node.content != "":
            if node.role == "assistant":
                count += 1
            node = node.parent
        return count

    assert depth(nodes[0]) == 2
    assert depth(nodes[1]) == 5
