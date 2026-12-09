"""Regression tests for patch_edit bugs found in the 2026-12 repo study.

Each test applies a unified diff with ``patch_edit`` and checks the file's lines.
Comparisons use ``splitlines()`` so they don't depend on trailing newlines.
"""

import pytest

from bots.tools.code_tools import patch_edit

pytestmark = pytest.mark.unit


def _apply(tmp_path, content, patch):
    path = tmp_path / "target.py"
    path.write_text(content, encoding="utf-8")
    result = patch_edit(str(path), patch)
    return result, path.read_text(encoding="utf-8").splitlines()


def test_interleaved_additions_go_to_their_own_positions(tmp_path):
    patch = "@@ -1,3 +1,5 @@\n a\n+x\n b\n+y\n c\n"
    result, lines = _apply(tmp_path, "a\nb\nc\n", patch)
    assert "Error" not in result, result
    assert lines == ["a", "x", "b", "y", "c"]


def test_non_adjacent_removals_are_applied(tmp_path):
    patch = "@@ -1,4 +1,2 @@\n a\n-b\n c\n-d\n"
    result, lines = _apply(tmp_path, "a\nb\nc\nd\n", patch)
    assert "Error" not in result, result
    assert lines == ["a", "c"]


def test_mixed_replace_and_insert_in_one_hunk(tmp_path):
    patch = "@@ -1,4 +1,4 @@\n one\n-two\n+TWO\n three\n+three-and-a-half\n four\n"
    result, lines = _apply(tmp_path, "one\ntwo\nthree\nfour\n", patch)
    assert "Error" not in result, result
    assert lines == ["one", "TWO", "three", "three-and-a-half", "four"]


def test_blank_context_line_is_kept_for_matching(tmp_path):
    content = "def f():\n    return 1\n\ndef g():\n    return 2\n"
    patch = "@@ -2,4 +2,4 @@\n     return 1\n \n def g():\n-    return 2\n+    return 3\n"
    result, lines = _apply(tmp_path, content, patch)
    assert "Error" not in result, result
    assert lines == ["def f():", "    return 1", "", "def g():", "    return 3"]


def test_blank_context_line_after_dedent_is_kept(tmp_path):
    # textwrap.dedent turns a " " context line into "", which used to be dropped.
    content = "x = 1\n\ny = 2\n"
    patch = "@@ -1,3 +1,3 @@\n x = 1\n\n-y = 2\n+y = 3\n"
    result, lines = _apply(tmp_path, content, patch)
    assert "Error" not in result, result
    assert lines == ["x = 1", "", "y = 3"]


def test_wrong_line_number_picks_nearest_match(tmp_path):
    content = "def first():\n    x = 1\n    return None\n\ndef second():\n    y = 2\n    return None\n"
    # Stated line 8 is past the end; the nearest "return None" is line 7, not line 3.
    patch = "@@ -8,1 +8,2 @@\n     return None\n+    # marker\n"
    result, lines = _apply(tmp_path, content, patch)
    assert "Error" not in result, result
    assert lines[2] == "    return None" and lines[3] == ""
    assert lines[-1] == "    # marker"


def test_trailing_context_selects_the_right_occurrence(tmp_path):
    content = "a\nb\nX\n\na\nb\nY\n"
    # Header points at the first "a b"; only the second is followed by "Y".
    patch = "@@ -1,3 +1,4 @@\n a\n+n\n b\n Y\n"
    result, lines = _apply(tmp_path, content, patch)
    assert "Error" not in result, result
    assert lines == ["a", "b", "X", "", "a", "n", "b", "Y"]


def test_mismatched_trailing_context_still_applies(tmp_path):
    # Compatibility: trailing context that doesn't match used to be ignored.
    patch = "@@ -1,3 +1,4 @@\n a\n+x\n b\n zzz\n"
    result, lines = _apply(tmp_path, "a\nb\nc\n", patch)
    assert "Error" not in result, result
    assert lines == ["a", "x", "b", "c"]


def test_two_hunks_with_offsets(tmp_path):
    content = "\n".join(f"line{i}" for i in range(1, 11)) + "\n"
    patch = "@@ -2,2 +2,3 @@\n line2\n+inserted\n line3\n@@ -8,2 +9,2 @@\n line8\n-line9\n+LINE9\n"
    result, lines = _apply(tmp_path, content, patch)
    assert "Error" not in result, result
    assert lines[1:4] == ["line2", "inserted", "line3"]
    assert lines[8:10] == ["line8", "LINE9"]
