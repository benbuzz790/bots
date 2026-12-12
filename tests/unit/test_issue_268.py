"""Tests for issue #268: repair_mojibake missed many mojibake patterns.

Mojibake samples are written as UTF-8 byte strings so the pre-commit
"Repair mojibake" hook cannot rewrite this file.
"""

import pytest

from bots.tools.terminal_tools import _repair_mojibake_general, repair_mojibake


def _mojibake(text):
    """Mis-decode UTF-8 as cp1252; bytes cp1252 leaves undefined become C1 controls."""
    return "".join(bytes([b]).decode("cp1252", errors="ignore") or chr(b) for b in text.encode("utf-8"))


# (mojibake bytes as stored in the file, expected text) - taken from the issue
ISSUE_PATTERNS = [
    (b"\xc3\x83\xe2\x80\x94", "×"),  # multiplication sign
    (b"\xc3\x82\xc2\xb3", "³"),  # superscript three
    (b"\xc3\x82\xc2\xb2", "²"),  # superscript two
    (b"\xc3\xa2\xe2\x80\xa0\xe2\x80\x9c", "↓"),  # down arrow
    (b"\xc3\xa2\xe2\x80\xa0\xe2\x80\x99", "→"),  # right arrow
    (b"\xc3\xa2\xc2\x81\xc2\xbb\xc3\xa2\xc2\x81\xc2\xb6", "⁻⁶"),  # superscript -6
    (b"\xc3\xa2\xc2\x81\xc2\xb5", "⁵"),  # superscript five
    (b"\xc3\xa2\xc2\x81\xc2\xb4", "⁴"),  # superscript four
    (b"\xc3\xa2\xe2\x80\xb0\xc2\xa0", "≠"),  # not equal
    (_mojibake("├── │ └──").encode("utf-8"), "├── │ └──"),  # box drawing
]

# Valid non-ASCII text that must be left alone
VALID_TEXTS = [
    "café naïve résumé Straße à la façade, © 2024 ± 5°",
    "« Bonjour » été À ½ × ² Straß»",
    "中文测试 日本語のテキスト 한국어",
    "\U0001f600 ⭐ \U0001f680 → — “quoted” …",
    "Привет мир Ελληνικά",
]


@pytest.mark.parametrize("mojibake, expected", ISSUE_PATTERNS)
def test_issue_patterns_repaired_in_file(tmp_path, mojibake, expected):
    path = tmp_path / "doc.md"
    path.write_bytes(b"value: " + mojibake + b" end\n")
    result = repair_mojibake(str(path), backup="false")
    assert result.startswith("Repaired"), result
    assert path.read_bytes().decode("utf-8") == f"value: {expected} end\n"


@pytest.mark.parametrize("mojibake, expected", ISSUE_PATTERNS)
def test_issue_patterns_repaired_in_text(mojibake, expected):
    repaired, count, _ = _repair_mojibake_general(mojibake.decode("utf-8"))
    assert repaired == expected
    assert count >= 1


def test_double_encoded_mojibake_repaired():
    text = _mojibake(_mojibake("→"))
    assert _repair_mojibake_general(text)[0] == "→"


def test_emoji_mojibake_repaired():
    text = _mojibake("⭐ \U0001f600")
    assert _repair_mojibake_general(text)[0] == "⭐ \U0001f600"


@pytest.mark.parametrize("text", VALID_TEXTS)
def test_valid_text_unchanged(tmp_path, text):
    path = tmp_path / "valid.md"
    original = (text + "\n").encode("utf-8")
    path.write_bytes(original)
    result = repair_mojibake(str(path), backup="true")
    assert result.startswith("No mojibake found"), result
    assert path.read_bytes() == original
    assert not (tmp_path / "valid.md.bak").exists()
    assert _repair_mojibake_general(text) == (text, 0, {})


def test_mixed_valid_and_mojibake():
    text = "café " + _mojibake("—") + " 中文"
    assert _repair_mojibake_general(text)[0] == "café — 中文"


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"])
def test_line_endings_preserved(tmp_path, newline):
    path = tmp_path / "doc.md"
    mojibake = _mojibake("×").encode("utf-8")
    path.write_bytes(b"a " + mojibake + newline + b"b" + newline)
    repair_mojibake(str(path), backup="false")
    assert path.read_bytes() == "a ×".encode("utf-8") + newline + b"b" + newline


# Two-byte runs that decode to a letter outside Latin-1 are ambiguous: valid
# text such as a quoted letter forms them by chance (PR #276 review).
AMBIGUOUS_TEXTS = [
    "Der Buchstabe «Ä»",
    "Ä» Ð¿",
]


@pytest.mark.parametrize("text", AMBIGUOUS_TEXTS)
def test_ambiguous_two_byte_text_unchanged_by_default(tmp_path, text):
    path = tmp_path / "valid.md"
    original = (text + "\n").encode("utf-8")
    path.write_bytes(original)
    result = repair_mojibake(str(path), backup="false")
    assert result.startswith("No mojibake found"), result
    assert path.read_bytes() == original
    assert _repair_mojibake_general(text) == (text, 0, {})


def test_ambiguous_two_byte_repair_needs_opt_in(tmp_path):
    text = _mojibake("Привет")
    assert _repair_mojibake_general(text)[0] == text
    assert _repair_mojibake_general(text, aggressive=True)[0] == "Привет"
    path = tmp_path / "doc.md"
    path.write_bytes(text.encode("utf-8"))
    repair_mojibake(str(path), backup="false", aggressive="true")
    assert path.read_bytes().decode("utf-8") == "Привет"


def test_two_byte_off_keeps_ambiguous_latin1_text(tmp_path):
    """ "«Ã»" is valid text but also reads as mojibake for "«û"; the hook's setting keeps it."""
    text = "Der Buchstabe «Ã» und «Ä»"
    assert _repair_mojibake_general(text, two_byte=False)[0] == text
    path = tmp_path / "quoted.txt"
    path.write_text(text, encoding="utf-8")
    repair_mojibake(str(path), backup="false", two_byte="false")
    assert path.read_text(encoding="utf-8") == text


def test_two_byte_off_still_repairs_three_byte_mojibake():
    mojibake = "\u2192 \u2264".encode("utf-8").decode("cp1252")  # → ≤ read as cp1252
    assert _repair_mojibake_general(mojibake, two_byte=False)[0] == "\u2192 \u2264"


def test_hook_skips_two_byte_repairs(tmp_path, monkeypatch):
    import sys

    from bots.dev import repair_mojibake_hook

    path = tmp_path / "quoted.md"
    # Valid "«Ã»" next to real mojibake for → (the arrow's UTF-8 bytes read as cp1252)
    path.write_text("«Ã» " + "\u2192".encode("utf-8").decode("cp1252"), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["hook", str(path)])
    repair_mojibake_hook.main()
    assert path.read_text(encoding="utf-8") == "«Ã» \u2192"
