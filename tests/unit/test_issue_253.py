"""Issue #253: a new message sent from a tool-call node after tree navigation must keep its tool results.

The Anthropic API rejects a message list in which a tool_use block is not answered by a
tool_result block in the next message. After /up (or /left, /right) the cursor can sit on an
assistant node whose tool results already moved onto an earlier user reply. Sending a new
message from there attaches a new user reply, which must carry those results too.
"""

from bots.foundation.anthropic_bots import AnthropicNode
from bots.foundation.gemini_bots import GeminiNode
from bots.foundation.openai_bots import OpenAINode


def _assert_every_tool_use_answered(messages):
    """Each assistant tool_use must have a tool_result with its id in the next message."""
    for i, message in enumerate(messages):
        if message["role"] != "assistant":
            continue
        use_ids = {block["id"] for block in message["content"] if block.get("type") == "tool_use"}
        if not use_ids:
            continue
        assert i + 1 < len(messages), f"tool_use {use_ids} is the last message"
        following = messages[i + 1]
        result_ids = {block["tool_use_id"] for block in following["content"] if block.get("type") == "tool_result"}
        assert use_ids <= result_ids, f"tool_use ids without tool_result: {use_ids - result_ids}"


def _anthropic_tree_with_tool_turn():
    """root -> user -> assistant(tool_use t1) -> user(tool_result t1) -> assistant. Returns the tool node."""
    root = AnthropicNode(role="empty", content="")
    user = root._add_reply(role="user", content="list the files")
    tool_node = user._add_reply(role="assistant", content="~")
    tool_node._add_tool_calls([{"id": "toolu_1", "name": "ls", "input": {}}])
    # This is what the tool loop does: results wait on the assistant node ...
    tool_node._add_tool_results([{"tool_use_id": "toolu_1", "content": "a.py b.py"}])
    # ... and move onto the next user reply when it is added.
    result_node = tool_node._add_reply(role="user", content="")
    result_node._add_reply(role="assistant", content="There are two files.")
    return tool_node


def test_new_message_from_tool_node_keeps_tool_results():
    tool_node = _anthropic_tree_with_tool_turn()
    # /up brings the cursor back to the tool node; respond() then attaches the new prompt here.
    branch = tool_node._add_reply(role="user", content="actually, count them")
    messages = branch._build_messages()
    _assert_every_tool_use_answered(messages)
    assert messages[-1]["content"][-1] == {"type": "text", "text": "actually, count them"}


def test_results_are_not_duplicated_on_further_branches():
    tool_node = _anthropic_tree_with_tool_turn()
    tool_node._add_reply(role="user", content="first branch")
    second = tool_node._add_reply(role="user", content="second branch")
    ids = [r["tool_use_id"] for r in second.tool_results]
    assert ids == ["toolu_1"]
    _assert_every_tool_use_answered(second._build_messages())


def test_pending_results_still_take_priority():
    """A fresh tool turn (results pending on the node) behaves as before."""
    root = AnthropicNode(role="empty", content="")
    tool_node = root._add_reply(role="user", content="go")._add_reply(role="assistant", content="~")
    tool_node._add_tool_calls([{"id": "toolu_9", "name": "ls", "input": {}}])
    tool_node._add_tool_results([{"tool_use_id": "toolu_9", "content": "fresh"}])
    reply = tool_node._add_reply(role="user", content="")
    assert reply.tool_results == [{"tool_use_id": "toolu_9", "content": "fresh"}]
    assert tool_node.pending_results == []


def test_assistant_reply_does_not_receive_results():
    tool_node = _anthropic_tree_with_tool_turn()
    assistant_child = tool_node._add_reply(role="assistant", content="odd but allowed")
    assert assistant_child.tool_results == []


def _branch_has_results_after_calls(node_cls, result):
    root = node_cls(role="empty", content="")
    tool_node = root._add_reply(role="user", content="go")._add_reply(role="assistant", content="~")
    tool_node._add_tool_calls([{"id": "call_1", "name": "ls", "args": {}}])
    tool_node._add_tool_results([result])
    tool_node._add_reply(role="user", content="first")._add_reply(role="assistant", content="ok")
    branch = tool_node._add_reply(role="user", content="second")
    return tool_node, branch


def test_openai_keeps_results_on_the_tool_node():
    result = {"role": "tool", "tool_call_id": "call_1", "content": "a.py"}
    tool_node, branch = _branch_has_results_after_calls(OpenAINode, result)
    messages = branch._build_messages()
    call_index = next(i for i, m in enumerate(messages) if m.get("tool_calls"))
    assert messages[call_index + 1] == result


def test_gemini_keeps_results_on_the_tool_node():
    response = {"name": "ls", "response": {"output": "a.py"}}
    result = {"tool_call_id": "call_1", "content": "a.py", "functionResponse": response}
    tool_node, branch = _branch_has_results_after_calls(GeminiNode, result)
    messages = branch._build_messages()
    call_index = next(i for i, m in enumerate(messages) if any("functionCall" in p for p in m["parts"]))
    assert messages[call_index + 1] == {"role": "user", "parts": [{"functionResponse": response}]}
