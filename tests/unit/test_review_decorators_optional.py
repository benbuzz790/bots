"""Textual "None"/"null" handling for Optional parameters in toolify's input conversion."""

from typing import List, Optional, Union

from bots.dev.decorators import _convert_string_to_type, toolify


def test_optional_str_keeps_the_string_none():
    assert _convert_string_to_type("None", Optional[str]) == "None"
    assert _convert_string_to_type("null", Optional[str]) == "null"


def test_pep604_optional_str_keeps_the_string_none():
    assert _convert_string_to_type("None", str | None) == "None"


def test_union_with_str_keeps_the_string_none():
    assert _convert_string_to_type("None", Union[int, str, None]) == "None"


def test_real_none_still_passes_through():
    assert _convert_string_to_type(None, Optional[str]) is None


def test_non_string_optionals_still_map_text_null_to_none():
    assert _convert_string_to_type("None", Optional[int]) is None
    assert _convert_string_to_type("null", Optional[float]) is None
    assert _convert_string_to_type("None", Optional[List[int]]) is None
    assert _convert_string_to_type("5", Optional[int]) == 5


def test_toolified_tool_receives_heading_named_none():
    @toolify()
    def pick(path: str, coscope_with: Optional[str] = None) -> str:
        return repr(coscope_with)

    assert pick("f.md", coscope_with="None") == "'None'"
    assert pick("f.md") == "None"
