"""Second batch of CLI fixes that came out of the documentation review.

- /broadcast_fp runs the chosen pattern on the selected leaves and reports failures.
- Ctrl+C on a wrapped bot (after /load or a backup restore) reaches the worker thread,
  and the caller waits for it instead of returning while a tool is still running.
- Auto-stash includes untracked files, and /load_stash brings them back.
- @toolify converts string arguments for unions of several types.
"""

import os
import subprocess
import threading
import time
from typing import List, Optional, Union
from unittest.mock import patch

import pytest

import bots.dev.cli as cli_module
import bots.flows.functional_prompts as fp
from bots.dev.cli import CLIContext, DynamicFunctionalPromptHandler, SystemHandler, _broadcast_to_selected_leaves
from bots.dev.decorators import _convert_string_to_type, toolify
from bots.testing.mock_bot import MockBot
from bots.utils.interrupt_handler import InterruptibleOperation

# --- /broadcast_fp -------------------------------------------------------------------------


def _bot_with_two_leaves():
    bot = MockBot(autosave=False)
    bot.respond("start")
    start = bot.conversation
    fp.branch(bot, ["left", "right"])
    bot.conversation = start
    leaves = cli_module._find_leaves_util(start)
    assert len(leaves) == 2
    return bot, start, leaves


def _run_broadcast(bot, inputs, params):
    handler = DynamicFunctionalPromptHandler()
    answers = iter(inputs)
    with (
        patch("builtins.input", lambda *a, **k: next(answers)),
        patch.object(handler.collector, "collect_parameters", return_value=dict(params)),
    ):
        return handler.broadcast_fp(bot, CLIContext(), [])


def test_broadcast_runs_single_prompt_on_every_selected_leaf():
    bot, start, leaves = _bot_with_two_leaves()

    result = _run_broadcast(bot, ["all", "single_prompt"], {"prompt": "follow up", "_callback_type": "list"})

    assert "ran on 2 of 2 leaves" in result
    for leaf in leaves:
        assert [reply.content for reply in leaf.replies] == ["follow up"]
        assert leaf.replies[0].replies, "the prompt got no response"
    assert bot.conversation is start


def test_broadcast_runs_only_on_the_selected_leaf():
    bot, _start, leaves = _bot_with_two_leaves()

    result = _run_broadcast(bot, ["2", "chain"], {"prompt_list": ["one", "two"], "_callback_type": "list"})

    assert "ran on 1 of 1 leaves" in result
    assert leaves[0].replies == []
    assert leaves[1].replies[0].content == "one"


def test_broadcast_reports_failure_instead_of_completion():
    bot, _start, leaves = _bot_with_two_leaves()

    result = _run_broadcast(bot, ["all", "single_prompt"], {"prompt": "x", "no_such_argument": 1, "_callback_type": "list"})

    assert result.startswith("Broadcast failed")
    assert "complete" not in result.lower()
    assert "Leaf 1: TypeError" in result and "Leaf 2: TypeError" in result
    assert all(leaf.replies == [] for leaf in leaves)


def test_broadcast_helper_reports_partial_failure_and_restores_position():
    bot, start, leaves = _bot_with_two_leaves()

    def pattern(b, prompt):
        if b.conversation is leaves[0]:
            raise RuntimeError("boom")
        return fp.single_prompt(b, prompt)

    responses, failures = _broadcast_to_selected_leaves(bot, leaves, pattern, {"prompt": "go"})

    assert responses[0] is None and responses[1]
    assert failures == [(1, "RuntimeError: boom")]
    assert bot.conversation is start


# --- Ctrl+C reaches the worker thread -------------------------------------------------------


class _Interrupts:
    """Makes the caller's wait raise KeyboardInterrupt a set number of times, like Ctrl+C.

    `before_raise`, if set, runs in the caller just before each simulated Ctrl+C.
    """

    def __init__(self):
        self.interrupts_left = 0
        self.before_raise = None


@pytest.fixture
def interrupting_threads(monkeypatch):
    control = _Interrupts()
    original_wait = InterruptibleOperation._wait

    def wait(self, timeout):
        if control.interrupts_left > 0 and not self._done.is_set():
            control.interrupts_left -= 1
            if control.before_raise is not None:
                control.before_raise(self)
            else:
                time.sleep(0.05)  # let the worker get going
            raise KeyboardInterrupt()
        return original_wait(self, timeout)

    monkeypatch.setattr(InterruptibleOperation, "_wait", wait)
    yield control


def test_ctrl_c_is_raised_inside_the_worker_and_the_caller_waits(interrupting_threads):
    seen = {}

    def tool():
        try:
            for _ in range(2000):
                time.sleep(0.005)
            seen["finished"] = True
        except KeyboardInterrupt:
            time.sleep(0.2)  # cleanup, e.g. recording cancellation results
            seen["cleanup_done"] = True
            raise

    interrupting_threads.interrupts_left = 1
    op = InterruptibleOperation(check_interval=0.01)
    with pytest.raises(KeyboardInterrupt):
        op.run(tool)

    # The worker was interrupted, and run() returned only after its cleanup had finished.
    assert seen == {"cleanup_done": True}
    assert not op._thread.is_alive()


def test_second_ctrl_c_says_the_operation_is_still_running(interrupting_threads, capsys):
    release = threading.Event()

    def stubborn_tool():
        while not release.is_set():
            try:
                time.sleep(0.005)
            except KeyboardInterrupt:
                pass  # like a blocking call that cannot be stopped

    interrupting_threads.interrupts_left = 2
    op = InterruptibleOperation(check_interval=0.01)
    try:
        with pytest.raises(KeyboardInterrupt) as raised:
            op.run(stubborn_tool)
        assert "STILL RUNNING" in str(raised.value)
        assert "STILL RUNNING" in capsys.readouterr().err
    finally:
        release.set()
        op._thread.join(2)


def test_result_is_not_returned_when_interrupt_arrives_as_the_worker_finishes(interrupting_threads):
    # The worker is held until the caller is inside its wait, then allowed to finish, and
    # only then does Ctrl+C arrive. No sleeps, so scheduling cannot change the order.
    may_finish = threading.Event()

    def quick():
        assert may_finish.wait(5), "the caller never started waiting"
        return "done"

    def finish_worker_then_interrupt(op):
        may_finish.set()
        op._thread.join(5)
        assert op._done.is_set()

    interrupting_threads.interrupts_left = 1
    interrupting_threads.before_raise = finish_worker_then_interrupt
    with pytest.raises(KeyboardInterrupt):
        InterruptibleOperation(check_interval=0.01).run(quick)


def test_uninterrupted_run_still_returns_the_result():
    assert InterruptibleOperation(check_interval=0.01).run(lambda: 42) == 42


# --- auto-stash and untracked files ----------------------------------------------------------


def _git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


@pytest.fixture
def git_repo(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git("init", "-q", cwd=repo)
    _git("config", "user.email", "test@example.com", cwd=repo)
    _git("config", "user.name", "Test", cwd=repo)
    _git("config", "core.autocrlf", "false", cwd=repo)
    (repo / "tracked.txt").write_text("v1\n", encoding="utf-8")
    _git("add", "tracked.txt", cwd=repo)
    _git("commit", "-q", "-m", "initial", cwd=repo)
    monkeypatch.chdir(repo)
    # No API call for the stash message: the fallback message is used.
    monkeypatch.setattr(cli_module, "AnthropicBot", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no api")))
    return repo


def test_auto_stash_includes_untracked_files_and_keeps_them_in_place(git_repo):
    (git_repo / "new_file.txt").write_text("draft 1\n", encoding="utf-8")

    result = cli_module.create_auto_stash()

    assert "Auto-stash created:" in result
    assert (git_repo / "new_file.txt").read_text(encoding="utf-8") == "draft 1\n"
    assert "new_file.txt" in _git("ls-tree", "-r", "--name-only", "stash@{0}^3", cwd=git_repo)


def test_auto_stash_with_nothing_to_save(git_repo):
    assert cli_module.create_auto_stash() == "No changes to stash"


def test_load_stash_restores_an_untracked_file_that_was_edited(git_repo):
    new_file = git_repo / "new_file.txt"
    new_file.write_text("draft 1\n", encoding="utf-8")
    assert "Auto-stash created:" in cli_module.create_auto_stash()
    new_file.write_text("ruined by the bot\n", encoding="utf-8")

    result = SystemHandler().load_stash(None, CLIContext(), ["0"])

    assert "Successfully applied stash@{0}" in result
    assert new_file.read_text(encoding="utf-8") == "draft 1\n"
    # The version that was replaced is kept, and the message says where.
    assert (git_repo / "new_file.txt.before-stash").read_text(encoding="utf-8") == "ruined by the bot\n"
    assert "new_file.txt.before-stash" in result


def test_load_stash_restores_an_untracked_file_that_was_deleted(git_repo):
    new_file = git_repo / "new_file.txt"
    new_file.write_text("draft 1\n", encoding="utf-8")
    assert "Auto-stash created:" in cli_module.create_auto_stash()
    os.remove(new_file)

    result = SystemHandler().load_stash(None, CLIContext(), ["0"])

    assert "Successfully applied stash@{0}" in result
    assert new_file.read_text(encoding="utf-8") == "draft 1\n"
    assert not (git_repo / "new_file.txt.before-stash").exists()


# --- @toolify and unions of several types -----------------------------------------------------


@pytest.mark.parametrize(
    "value, hint, expected",
    [
        ("5", Union[int, float], 5),
        ("5.5", Union[int, float], 5.5),
        ("5", int | float, 5),
        ("5", Optional[Union[int, str]], 5),
        ("five", Optional[Union[int, str]], "five"),
        ("None", Optional[Union[int, str]], "None"),  # str is allowed, so "None" is a string
        ("None", Optional[Union[int, float]], None),
        ("true", Union[bool, int], True),
        ("1", Union[bool, int], 1),
        ("[1, 2]", Union[List[int], str], [1, 2]),
        ("abc", Union[int, float], "abc"),  # nothing fits: left alone
        (3, Union[int, float], 3),
    ],
)
def test_union_conversion(value, hint, expected):
    converted = _convert_string_to_type(value, hint)
    assert converted == expected
    assert type(converted) is type(expected)


def test_toolify_converts_union_arguments():
    @toolify()
    def scale(amount: int | float, factor: Optional[int | float] = None) -> str:
        """Multiply amount by factor."""
        return repr(amount * (factor if factor is not None else 1))

    assert scale(amount="4", factor="2.5") == "10.0"
    assert scale(amount="4", factor="None") == "4"
