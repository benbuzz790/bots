"""CLI fixes from the CodeRabbit review of PR #273.

- /broadcast_fp counts a pattern's returned failure (a None node) as a failed leaf, so it
  does not report "Broadcast complete" when no step produced a response.
- /load_stash does not remove or rename a path whose parent directory is a link out of the
  working tree.
- /load_stash names the files it renamed even when the apply then fails.
"""

import os
import subprocess
import sys

import pytest

import bots.dev.cli as cli_module
from bots.dev.cli import CLIContext, SystemHandler, _broadcast_to_selected_leaves, _parents_stay_in_tree
from bots.flows import functional_prompts as fp
from bots.testing.mock_bot import MockBot


def _bot_with_two_leaves():
    bot = MockBot(autosave=False)
    bot.respond("start")
    start = bot.conversation
    fp.branch(bot, ["left", "right"])
    bot.conversation = start
    leaves = cli_module._find_leaves_util(start)
    assert len(leaves) == 2
    return bot, start, leaves


# --- broadcast: returned failure sentinels ---------------------------------------------------


def test_branch_style_failure_sentinels_count_as_failures():
    bot, start, leaves = _bot_with_two_leaves()

    def pattern(b, prompt):
        # What fp.branch returns when every branch raised inside it.
        return [None, None], [None, None]

    responses, failures = _broadcast_to_selected_leaves(bot, leaves, pattern, {"prompt": "go"})

    assert responses == [None, None]
    assert [number for number, _ in failures] == [1, 2]
    assert "2 of 2 steps failed" in failures[0][1]
    assert bot.conversation is start


def test_partial_branch_failure_keeps_the_successful_response():
    bot, _start, leaves = _bot_with_two_leaves()

    def pattern(b, prompt):
        response, node = fp.single_prompt(b, prompt)
        return [response, None], [node, None]

    responses, failures = _broadcast_to_selected_leaves(bot, leaves[:1], pattern, {"prompt": "go"})

    assert responses[0]
    assert failures == [(1, "1 of 2 steps failed (see the log)")]


def test_single_result_with_no_node_is_a_failure():
    bot, _start, leaves = _bot_with_two_leaves()

    responses, failures = _broadcast_to_selected_leaves(bot, leaves[:1], lambda b, prompt: (None, None), {"prompt": "go"})

    assert responses == [None]
    assert failures == [(1, "the pattern failed (see the log)")]


def test_empty_response_with_a_real_node_is_a_success():
    bot, _start, leaves = _bot_with_two_leaves()

    responses, failures = _broadcast_to_selected_leaves(bot, leaves[:1], lambda b, prompt: ("", leaves[0]), {"prompt": "go"})

    assert responses == [""]
    assert failures == []


# --- load_stash: repository helpers -----------------------------------------------------------


def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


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
    return repo


def _link_directory(link, target):
    """Make `link` a directory link to `target`: a symlink, or a junction on Windows without symlink rights."""
    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except (OSError, NotImplementedError):
        pass
    if sys.platform == "win32":
        result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
        if result.returncode == 0:
            return
    pytest.skip("cannot create a directory link here")


# --- load_stash: links out of the tree --------------------------------------------------------


def test_parents_stay_in_tree_rejects_a_linked_parent(tmp_path):
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (root / "real").mkdir()
    _link_directory(root / "linked", outside)

    assert _parents_stay_in_tree(str(root), "real/file.txt")
    assert _parents_stay_in_tree(str(root), "file.txt")
    assert _parents_stay_in_tree(str(root), "missing/file.txt")
    assert not _parents_stay_in_tree(str(root), "linked/file.txt")


def test_load_stash_leaves_a_file_behind_a_linked_parent_alone(git_repo, tmp_path):
    (git_repo / "dir").mkdir()
    (git_repo / "dir" / "file.txt").write_text("stashed\n", encoding="utf-8")
    _git("stash", "push", "-u", "-q", "-m", "with dir", cwd=git_repo)
    assert not (git_repo / "dir").exists()

    outside = tmp_path / "outside"
    outside.mkdir()
    external = outside / "file.txt"
    external.write_text("not yours\n", encoding="utf-8")
    _link_directory(git_repo / "dir", outside)

    SystemHandler().load_stash(None, CLIContext(), ["0"])

    # Neither removed nor renamed through the link.
    assert external.read_text(encoding="utf-8") == "not yours\n"
    assert sorted(p.name for p in outside.iterdir()) == ["file.txt"]


# --- load_stash: report renames when the apply fails ------------------------------------------


def test_failed_apply_still_names_the_renamed_files(git_repo):
    new_file = git_repo / "new.txt"
    new_file.write_text("stashed\n", encoding="utf-8")
    (git_repo / "tracked.txt").write_text("stashed change\n", encoding="utf-8")
    _git("stash", "push", "-u", "-q", "-m", "both", cwd=git_repo)

    # A different untracked new.txt gets renamed; a local edit to tracked.txt makes the apply fail.
    new_file.write_text("current\n", encoding="utf-8")
    (git_repo / "tracked.txt").write_text("local edit\n", encoding="utf-8")

    result = SystemHandler().load_stash(None, CLIContext(), ["0"])

    assert result.startswith("Git error")
    assert "new.txt -> new.txt.before-stash" in result
    assert (git_repo / "new.txt.before-stash").read_text(encoding="utf-8") == "current\n"
