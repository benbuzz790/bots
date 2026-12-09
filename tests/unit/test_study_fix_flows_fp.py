"""Regression tests for functional_prompts bugs found in the bots study (fix/study-major-bugs).

Each test fails on main 73d7e82 and passes after the fix.
No network, no API keys: uses bots.testing.MockBot.
"""

import logging
import os
import threading

import pytest

import bots.flows.functional_prompts as fp
from bots.flows.recombinators import recombinators
from bots.foundation.base import ConversationNode
from bots.testing import MockBot


def _all_parents_consistent(root):
    """Every node appears exactly once, under the parent its .parent points to."""
    seen = set()
    stack = [root]
    while stack:
        node = stack.pop()
        for child in node.replies:
            assert child.parent is node, "child is listed under a node that is not its parent"
            assert id(child) not in seen, "node appears under more than one parent"
            seen.add(id(child))
            stack.append(child)


# --- 1. five_iterations ---------------------------------------------------


def test_five_iterations_is_a_real_stop_condition():
    bot = MockBot()
    results = [fp.conditions.five_iterations(bot) for _ in range(5)]
    assert results == [False, False, False, False, True]


def test_five_iterations_resets_and_counts_per_bot():
    a, b = MockBot(), MockBot()
    for _ in range(5):
        fp.conditions.five_iterations(a)
    # a has reset after reaching 5; b has its own count
    assert fp.conditions.five_iterations(a) is False
    assert fp.conditions.five_iterations(b) is False


# --- 2. recombine / tree_of_thought ---------------------------------------


def test_tree_of_thought_does_not_crash_and_keeps_branches():
    bot = MockBot()
    bot.respond("start")
    start = bot.conversation
    response, node = fp.tree_of_thought(bot, ["one", "two"], recombinators.concatenate)
    assert response
    assert node is not None
    assert bot.conversation is node
    assert len(start.replies) == 2
    _all_parents_consistent(start)


def test_recombine_appends_fresh_node_without_overwriting():
    bot = MockBot()
    bot.respond("start")
    start = bot.conversation
    responses, nodes = fp.branch(bot, ["a", "b"])
    bot.conversation = start
    existing = list(start.replies)

    def fresh(responses, nodes):
        return "combined", ConversationNode("combined", "assistant")

    response, node = fp.recombine(bot, responses, nodes, fresh)
    assert response == "combined"
    assert start.replies[: len(existing)] == existing, "an existing branch was overwritten"
    assert start.replies[-1] is node and node.parent is start
    assert bot.conversation is node


def test_recombine_with_none_node_leaves_tree_alone():
    bot = MockBot()
    bot.respond("start")
    start = bot.conversation
    before = list(start.replies)
    response, node = fp.recombine(bot, [], [], lambda r, n: ("", None))
    assert node is None
    assert start.replies == before
    assert bot.conversation is start


# --- 3. par_* temp files ----------------------------------------------------


@pytest.mark.parametrize("which", ["par_branch", "par_branch_while"])
def test_par_functions_restore_filename_and_leave_no_temp_file(tmp_path, monkeypatch, which):
    monkeypatch.chdir(tmp_path)
    bot = MockBot()
    bot.respond("start")
    bot.filename = "mine.bot"
    bot.autosave = True  # set after respond: autosave itself writes quicksave.bot to cwd (separate issue)
    if which == "par_branch":
        responses, nodes = fp.par_branch(bot, ["a", "b"])
    else:
        responses, nodes = fp.par_branch_while(bot, ["a", "b"], stop_condition=lambda b: True)
    assert all(r is not None for r in responses)
    assert bot.filename == "mine.bot"
    assert bot.autosave is True
    leftovers = [p for p in os.listdir(tmp_path) if p.endswith(".bot") and p != "mine.bot"]
    assert leftovers == []


def test_concurrent_par_branch_calls_do_not_share_a_temp_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    bots_ = [MockBot(name=f"bot{i}") for i in range(3)]
    for b in bots_:
        b.respond("start")
    results = {}

    def run(i):
        results[i] = fp.par_branch(bots_[i], ["x", "y"])

    threads = [threading.Thread(target=run, args=(i,)) for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for i in range(3):
        responses, nodes = results[i]
        assert all(r is not None for r in responses)
        # every branch was attached to its own bot's tree
        for n in nodes:
            root = n
            while root.parent:
                root = root.parent
            own_root = bots_[i].conversation
            while own_root.parent:
                own_root = own_root.parent
            assert root is own_root


# --- 4. broadcast -----------------------------------------------------------


@pytest.mark.parametrize("which", ["broadcast_to_leaves", "broadcast_fp"])
def test_broadcast_on_a_leaf_start_node_adds_one_child(tmp_path, monkeypatch, which):
    monkeypatch.chdir(tmp_path)
    bot = MockBot()
    bot.respond("start")
    start = bot.conversation  # a leaf
    if which == "broadcast_to_leaves":
        fp.broadcast_to_leaves(bot, "go", skip=[])
    else:
        fp.broadcast_fp(bot, fp.single_prompt, prompt="go")
    assert len(start.replies) == 1
    _all_parents_consistent(start)
    leftovers = [p for p in os.listdir(tmp_path) if p.endswith(".bot")]
    assert leftovers == []


def test_broadcast_continues_each_leaf_without_tangling_the_tree(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    bot = MockBot()
    bot.respond("start")
    start = bot.conversation
    fp.branch(bot, ["a", "b"])
    bot.conversation = start
    leaves = []
    stack = [start]
    while stack:
        n = stack.pop()
        if n.replies:
            stack.extend(n.replies)
        else:
            leaves.append(n)
    assert len(leaves) == 2
    fp.broadcast_to_leaves(bot, "go", skip=[])
    assert len(start.replies) == 2, "broadcast must not hang new nodes off the start node"
    for leaf in leaves:
        assert len(leaf.replies) == 1
    _all_parents_consistent(start)
    assert bot.conversation is start


# --- 5. swallowed exceptions are logged -------------------------------------


def test_par_dispatch_logs_failures(caplog):
    def boom(bot, **kwargs):
        raise RuntimeError("kaboom")

    with caplog.at_level(logging.ERROR, logger=fp.__name__):
        results = fp.par_dispatch([MockBot()], boom)
    assert results == [(None, None)]
    assert any("kaboom" in (r.exc_text or "") or "kaboom" in r.getMessage() for r in caplog.records)
