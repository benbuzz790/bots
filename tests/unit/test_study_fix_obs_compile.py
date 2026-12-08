"""Regression tests for bots.utils.compile_bot_errors tool-result parsing."""

import json

from bots.utils.compile_bot_errors import find_tool_results, has_error_content, process_bot_file


def _doc(*results):
    return json.dumps({"conversation": {"role": "user", "tool_results": list(results), "replies": []}})


def test_content_with_braces_is_found():
    result = {"type": "tool_result", "tool_use_id": "t1", "content": "Error: {x} failed in def f(): return {}"}
    found = [json.loads(s) for s in find_tool_results(_doc(result))]
    assert found == [result]


def test_tool_use_id_first_key_order():
    result = {"tool_use_id": "t1", "type": "tool_result", "content": "Error: boom"}
    found = [json.loads(s) for s in find_tool_results(_doc(result))]
    assert found == [result]


def test_list_of_blocks_content():
    result = {"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": "Tool Failed: exception"}]}
    found = find_tool_results(_doc(result))
    assert len(found) == 1
    assert has_error_content(found[0]) is True


def test_non_error_result_ignored(tmp_path):
    ok = {"type": "tool_result", "tool_use_id": "t1", "content": "all good"}
    bad = {"type": "tool_result", "tool_use_id": "t2", "content": [{"type": "text", "text": "Error: {nested} json"}]}
    path = tmp_path / "x.bot"
    path.write_text(_doc(ok, bad), encoding="utf-8")
    assert process_bot_file(str(path)) == ["Error: {nested} json"]


def test_non_json_content_fallback():
    text = 'log prefix {"type": "tool_result", "content": "Error: {a: 1}"} trailing } junk'
    found = [json.loads(s) for s in find_tool_results(text)]
    assert found == [{"type": "tool_result", "content": "Error: {a: 1}"}]
