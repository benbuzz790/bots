"""Union conversion fixes from the review of PR #273.

- A boolean word with surrounding spaces converts to the right bool.
- A member of a str-based Enum counts as a successful conversion.
"""

import enum
from typing import Union

import pytest

from bots.dev.decorators import _convert_to_union_member, toolify


class Mode(str, enum.Enum):
    READ = "read"
    WRITE = "write"


@pytest.mark.parametrize("word", ["false", " false ", "FALSE", "\tfalse\n"])
def test_false_words_convert_to_false(word):
    assert _convert_to_union_member(word, [bool, int]) is False


@pytest.mark.parametrize("word", ["true", " true ", "True"])
def test_true_words_convert_to_true(word):
    assert _convert_to_union_member(word, [bool, int]) is True


def test_numbers_still_convert_to_int_when_bool_is_a_member():
    assert _convert_to_union_member("5", [bool, int]) == 5
    assert type(_convert_to_union_member("5", [bool, int])) is int


def test_str_enum_member_is_accepted():
    converted = _convert_to_union_member("read", [Mode, int])
    assert converted is Mode.READ
    assert converted.name == "READ"


def test_value_no_member_accepts_stays_a_plain_string():
    converted = _convert_to_union_member("delete", [Mode, int])
    assert converted == "delete"
    assert type(converted) is str


def test_toolify_passes_enum_member_to_the_tool():
    @toolify()
    def pick(mode: Union[Mode, int]) -> str:
        """Return the name of the chosen mode."""
        return mode.name if isinstance(mode, Mode) else f"int:{mode}"

    assert pick("read") == "READ"
    assert pick("3") == "int:3"


def test_toolify_passes_false_for_padded_word():
    @toolify()
    def flag(on: Union[bool, int]) -> str:
        """Report the flag."""
        return repr(on)

    assert flag(" false ") == "False"
