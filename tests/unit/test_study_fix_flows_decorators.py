"""Regression tests for decorator bugs found in the bots study (fix/study-major-bugs)."""

import io
import sys
from typing import Dict, List, Optional

import pytest

import bots.dev.decorators as decorators
from bots.dev.decorators import _convert_string_to_type, _log_error_to_file, debug_on_error, log_errors, toolify


@pytest.fixture
def log_dir(tmp_path, monkeypatch):
    """Redirect error_log.txt into tmp_path (the log path is derived from the module __file__)."""
    monkeypatch.setattr(decorators, "__file__", str(tmp_path / "decorators.py"))
    return tmp_path


class TestLogErrorToFile:
    def test_no_args_does_not_raise(self, log_dir):
        _log_error_to_file("my_func", "boom")
        text = (log_dir / "error_log.txt").read_text(encoding="utf-8")
        assert "Function: my_func" in text
        assert "boom" in text
        assert "Arguments:" not in text

    def test_with_args_still_logged(self, log_dir):
        _log_error_to_file("my_func", "boom", (1,), {"a": 2})
        text = (log_dir / "error_log.txt").read_text(encoding="utf-8")
        assert "args=(1,)" in text and "kwargs={'a': 2}" in text

    def test_log_errors_logs_tool_failed_results(self, log_dir):
        @log_errors
        def tool():
            return "Tool Failed: file not found"

        assert tool() == "Tool Failed: file not found"
        assert "file not found" in (log_dir / "error_log.txt").read_text(encoding="utf-8")


class TestDebugOnError:
    def test_reraises_with_non_interactive_stdin(self, monkeypatch, capsys):
        monkeypatch.setattr(sys, "stdin", io.StringIO(""))

        @debug_on_error
        def bad():
            raise ValueError("original")

        with pytest.raises(ValueError, match="original"):
            bad()

    def test_returns_value_when_no_error(self):
        @debug_on_error
        def good():
            return 42

        assert good() == 42


class TestToolifyInterrupts:
    def test_bare_keyboard_interrupt_propagates(self):
        @toolify()
        def tool():
            raise KeyboardInterrupt()

        with pytest.raises(KeyboardInterrupt):
            tool()

    def test_keyboard_interrupt_with_message_still_converted(self):
        @toolify()
        def tool():
            raise KeyboardInterrupt("Address already in use")

        result = tool()
        assert "Tool Failed:" in result and "Address already in use" in result

    def test_system_exit_propagates(self):
        @toolify()
        def tool():
            raise SystemExit(3)

        with pytest.raises(SystemExit):
            tool()


class TestConvertStringToType:
    @pytest.mark.parametrize("hint", [List[str], list[str]])
    def test_parameterised_list(self, hint):
        assert _convert_string_to_type("['a', 'b']", hint) == ["a", "b"]

    def test_list_value_already_list(self):
        assert _convert_string_to_type(["a"], List[str]) == ["a"]

    def test_parameterised_dict(self):
        assert _convert_string_to_type("{'a': 1}", Dict[str, int]) == {"a": 1}

    def test_optional_int_converted(self):
        assert _convert_string_to_type("5", Optional[int]) == 5

    @pytest.mark.parametrize("raw", ["None", "null", "none"])
    def test_optional_int_none_strings(self, raw):
        assert _convert_string_to_type(raw, Optional[int]) is None

    @pytest.mark.parametrize("raw", ["none", "null", "None"])
    def test_bool_none_strings_are_false(self, raw):
        assert _convert_string_to_type(raw, bool) is False

    @pytest.mark.parametrize("raw", ["none", "null"])
    def test_optional_bool_none_strings_are_none(self, raw):
        assert _convert_string_to_type(raw, Optional[bool]) is None

    @pytest.mark.parametrize(
        "raw,expected",
        [("true", True), ("false", False), ("1", True), ("0", False), ("yes", True), ("no", False)],
    )
    def test_bool_strings_unchanged(self, raw, expected):
        assert _convert_string_to_type(raw, bool) is expected

    def test_json_style_list(self):
        assert _convert_string_to_type("[true, false, null]", list) == [True, False, None]

    def test_json_style_dict(self):
        assert _convert_string_to_type('{"a": true, "b": null}', dict) == {"a": True, "b": None}

    def test_toolify_with_list_hint(self):
        @toolify()
        def join(items: List[str]) -> str:
            return ",".join(items)

        assert join("['a', 'b']") == "a,b"
