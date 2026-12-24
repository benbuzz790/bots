import ast
import copy
import dis
import functools
import hashlib
import importlib
import inspect
import json
import logging
import os
import re
import sys
import textwrap
import time
import types
from abc import ABC, abstractmethod
from contextlib import contextmanager
from dataclasses import dataclass
from types import ModuleType
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Tuple, Type

from bots.foundation.models import Engines, Model, ModelResolutionError, allow_retired_models, resolve_model  # noqa: F401
from bots.utils.helpers import _py_ast_to_source, formatted_datetime

# Module-level logger
logger = logging.getLogger(__name__)

# OpenTelemetry imports with graceful degradation
try:
    from bots.observability.tracing import get_default_tracing_preference, get_tracer, is_tracing_enabled

    tracer = get_tracer(__name__)
    TRACING_AVAILABLE = True
except ImportError:
    TRACING_AVAILABLE = False
    tracer = None

    # Provide dummy functions if import fails
    def is_tracing_enabled():
        """Checks if tracing functionality is currently enabled.

        Returns:
            bool: False, indicating tracing is disabled.
        """
        return False

    def get_default_tracing_preference():
        """Returns the default tracing preference setting.

        Returns:
            bool: False, indicating tracing is disabled by default.
        """
        return False


# Import callbacks with graceful degradation
try:
    from bots.observability.callbacks import BotCallbacks

    CALLBACKS_AVAILABLE = True
except ImportError:
    CALLBACKS_AVAILABLE = False
    BotCallbacks = None

# Import metrics with graceful degradation
try:
    from bots.observability import metrics

    METRICS_AVAILABLE = True
except ImportError:
    METRICS_AVAILABLE = False
    metrics = None


def _metrics_bot_id(bot: Any) -> Optional[str]:
    """The bot's ``bot_id`` for per-bot metrics, or None if per-bot tracking is off for it."""
    return getattr(bot, "bot_id", None) or None


def _provider_and_model(bot: Any) -> Tuple[str, str]:
    """(provider, model id) of a bot, as strings, for metric attributes and callback metadata."""
    engine = getattr(bot, "model_engine", None)
    provider = getattr(engine, "provider", None) or "unknown"
    model = getattr(engine, "value", None) or str(engine)
    return str(provider), str(model)


def notify_callbacks(bot: Any, event: str, *args: Any, **kwargs: Any) -> None:
    """Call ``bot.callbacks.<event>(*args, **kwargs)`` if the bot has callbacks.

    A callback that raises an Exception is logged and ignored: observers must not
    break the bot. KeyboardInterrupt is not caught.
    """
    callbacks = getattr(bot, "callbacks", None)
    if not callbacks:
        return
    try:
        getattr(callbacks, event)(*args, **kwargs)
    except Exception as e:
        logger.warning(f"Callback {event} failed: {e}")


@contextmanager
def bot_step(bot: Any, step_name: str, **metadata: Any):
    """Report one processing step of ``bot`` to its callbacks.

    Calls on_step_start, then on_step_complete (metadata gains ``duration``) or
    on_step_error. The "build_messages" step also records the
    ``bot.message_building_duration`` metric. Mailboxes wrap message building in
    ``with bot_step(bot, "build_messages"):``; the Bot class wraps
    "process_response" and "execute_tools" itself.
    """
    meta = dict(metadata)
    notify_callbacks(bot, "on_step_start", step_name, metadata=dict(meta))
    start = time.time()
    try:
        yield
    except Exception as e:
        meta["duration"] = time.time() - start
        notify_callbacks(bot, "on_step_error", step_name, e, metadata=meta)
        raise
    duration = time.time() - start
    if step_name == "build_messages" and METRICS_AVAILABLE and metrics:
        try:
            provider, model = _provider_and_model(bot)
            metrics.record_message_building(duration, provider, model, bot_id=_metrics_bot_id(bot))
        except Exception as e:
            logger.warning(f"Failed to record message building metric: {e}")
    meta["duration"] = duration
    notify_callbacks(bot, "on_step_complete", step_name, metadata=meta)


"""Core foundation classes for the bots framework.
This module provides the fundamental abstractions and base classes that power the bots framework:
- Bot: Abstract base class for all LLM implementations
- ToolHandler: Manages function/module tools with context preservation
- ConversationNode: Tree-based conversation storage
- Mailbox: Abstract interface for LLM service communication
- Engines: re-exported from bots.foundation.models (now named Model)
The classes in this module are designed to:
- Provide a consistent interface across different LLM implementations
- Enable sophisticated context and tool management
- Support complete bot portability and state preservation
- Handle conversation branching and context management efficiently
Example:
    `python
    from bots import AnthropicBot
    import my_tools
    # Create a bot with tools
    bot = AnthropicBot()
    bot.add_tools(my_tools)
    # Basic interaction
    response = bot.respond("Hello!")
    # Save bot state
    bot.save("my_bot.bot")
    `
"""


def load(filepath: str) -> "Bot":
    """Load a saved bot from a file.

    Use when you need to restore a previously saved bot with its complete state,
    including conversation history, tools, and configuration.

    Parameters:
        filepath (str): Path to the .bot file containing the saved bot state

    Returns:
        Bot: A reconstructed Bot instance with the saved state

    Example:
        ```python
        bot = bots.load("my_saved_bot.bot")
        bot.respond("Continue our previous conversation")
        ```
    """
    return Bot.load(filepath)


def _result_id(result: Dict[str, Any]) -> Optional[str]:
    """The id of the tool call a result answers (Anthropic tool_use_id, OpenAI/Gemini tool_call_id)."""
    return result.get("tool_use_id") or result.get("tool_call_id")


class ConversationNode:
    """Tree-based storage for conversation history and tool interactions.

    ConversationNode implements a linked tree structure that enables sophisticated
    conversation management, including branching conversations and tool usage tracking.
    Each node represents a message in the conversation and can have multiple replies,
    forming a tree structure.

    Attributes:
        role (str): The role of the message sender ('user', 'assistant', etc.)
        content (str): The message content
        parent (ConversationNode): Reference to the parent node
        replies (List[ConversationNode]): List of reply nodes
        tool_calls (List[Dict]): Tool invocations made in this message
        tool_results (List[Dict]): Results from tool executions
        pending_results (List[Dict]): Tool results waiting to be processed

    Example:
        ```python
        # Create a conversation tree
        root = ConversationNode(role='user', content='Hello')
        response = root._add_reply(role='assistant', content='Hi there!')
        ```
    """

    def __init__(
        self,
        content: str,
        role: str,
        tool_calls: Optional[List[Dict]] = None,
        tool_results: Optional[List[Dict]] = None,
        pending_results: Optional[List[Dict]] = None,
        **kwargs,
    ) -> None:
        """Initialize a new ConversationNode.

        Args:
        content (str): The message content
        role (str): The role of the message sender
        tool_calls (Optional[List[Dict]]): Tool invocations made in this message
        tool_results (Optional[List[Dict]]): Results from tool executions
        pending_results (Optional[List[Dict]]): Tool results waiting to be processed
        **kwargs: Additional attributes to set on the node
        """
        self.content = content
        self.role = role
        self.parent: ConversationNode = None
        self.replies: list[ConversationNode] = []
        self.tool_calls = tool_calls or []
        self._tool_results = tool_results or []
        self.pending_results = pending_results or []
        for key, value in kwargs.items():
            setattr(self, key, value)

    @property
    def tool_results(self):
        """Get tool results."""
        return self._tool_results

    @tool_results.setter
    def tool_results(self, value):
        """Set tool results with validation."""
        validation_errors = []
        if value is not None and (not isinstance(value, list)):
            validation_errors.append(f"tool_results must be a list, got {type(value)}")
        if isinstance(value, list):
            for i, result in enumerate(value):
                if not isinstance(result, dict):
                    validation_errors.append(f"tool_results[{i}] must be a dict, got {type(result)}")
                    continue
                # Check for either tool_use_id (Anthropic) or tool_call_id (OpenAI) or role (OpenAI tool messages)
                has_id = "tool_use_id" in result or "tool_call_id" in result or result.get("role") == "tool"
                if not has_id:
                    validation_errors.append(f"tool_results[{i}] missing required key 'tool_use_id' or 'tool_call_id'")
                # Only validate tool_use_id format if it exists (Anthropic-specific)
                if "tool_use_id" in result and not isinstance(result["tool_use_id"], str):
                    validation_errors.append(
                        f"tool_results[{i}]['tool_use_id'] must be a string, got {type(result['tool_use_id'])}"
                    )
                if "content" not in result:
                    validation_errors.append(f"tool_results[{i}] missing required key 'content'")
            if value:
                tool_use_ids = [r.get("tool_use_id") for r in value if isinstance(r, dict) and "tool_use_id" in r]
                if len(tool_use_ids) != len(set(tool_use_ids)):
                    validation_errors.append("Duplicate tool_use_ids found in tool_results")
        # Relax the role validation - only enforce for Anthropic (which uses tool_use_id)
        if value and self.role != "user":
            # Check if these are Anthropic-style results (have tool_use_id)
            has_anthropic_style = any(isinstance(r, dict) and "tool_use_id" in r for r in value)
            if has_anthropic_style:
                validation_errors.append(
                    f"tool_results should only be set on user role nodes, but this node has role '{self.role}'"
                )

        if validation_errors:
            raise ValueError(f"Invalid tool_results: {'; '.join(validation_errors)}")

        self._tool_results = value or []

    @staticmethod
    def _create_empty(cls: Optional[Type["ConversationNode"]] = None) -> "ConversationNode":
        """Create an empty root node.

        Use when initializing a new conversation tree that needs an empty root.

        Parameters:
            cls (Optional[Type[ConversationNode]]): Optional specific node class to use

        Returns:
            ConversationNode: An empty node with role='empty' and no content
        """
        if cls:
            return cls(role="empty", content="")
        return ConversationNode(role="empty", content="")

    def _is_empty(self) -> bool:
        """Check if this is an empty root node.

        Returns:
            bool: True if this is an empty root node, False otherwise
        """
        return self.role == "empty" and self.content == ""

    def _add_reply(self, **kwargs) -> "ConversationNode":
        """Add a new reply node to this conversation node.

        Creates a new node as a child of this one, handling tool context
        synchronization between siblings.

        Returns:
            ConversationNode: The newly created reply node

        Example:
            ```python
            node = root._add_reply(content="Hello", role="user")
            response = node._add_reply(content="Hi!", role="assistant")
            ```
        """
        reply = type(self)(**kwargs)
        carried = self._results_held_by_replies() if reply.role == "user" else []
        reply.parent = self
        self.replies.append(reply)
        if self.pending_results:
            reply.tool_results.extend(self.pending_results)
            self.pending_results = []
        if carried:
            held = {_result_id(r) for r in reply.tool_results}
            reply.tool_results.extend(dict(r) for r in carried if _result_id(r) not in held)
        return reply

    def _results_held_by_replies(self) -> List[Dict[str, Any]]:
        """Results for this node's tool calls that live only on its existing replies.

        Once a tool turn's results have moved onto the first user reply, a later reply
        (a new branch, e.g. after /up) would leave the tool calls unanswered, which the
        Anthropic API rejects (issue #253). _add_reply copies these onto the new reply.
        Results kept on this node itself (OpenAI, Gemini) or still pending are not returned.
        """
        if self.role != "assistant" or not self.tool_calls:
            return []
        call_ids = {call.get("id") for call in self.tool_calls if isinstance(call, dict) and call.get("id")}
        held = {_result_id(r) for r in self.tool_results + self.pending_results}
        found: Dict[str, Dict[str, Any]] = {}
        for reply in self.replies:
            for result in reply.tool_results:
                result_id = _result_id(result)
                if result_id in call_ids and result_id not in held:
                    # The latest reply wins: an earlier one, added while the tool was still
                    # running, holds only a stand-in.
                    found[result_id] = result
        return list(found.values())

    def _sync_tool_context(self) -> None:
        """Synchronize tool results across all sibling nodes of self.

        Use when tool results need to be shared between parallel conversation branches.
        Takes the union of all tool results from sibling nodes and ensures each sibling
        has access to all results.

        Side Effects:
            Updates tool_results for all sibling nodes to include all unique results.
        """
        if self.role != "user":
            return
        if not self.parent or self.parent.role != "assistant":
            return
        if not self.parent.tool_calls:
            return
        if self.parent and self.parent.replies:
            tool_results_dict = {}
            siblings = [node for node in self.parent.replies if node != self] + [self]
            for node in siblings:
                for result in node.tool_results:
                    result_str = str(sorted(result.items()))
                    tool_id = hashlib.md5(result_str.encode(), usedforsecurity=False).hexdigest()
                    tool_results_dict[tool_id] = result
            all_tool_results = list(tool_results_dict.values())
            for sibling in self.parent.replies:
                sibling.tool_results = all_tool_results.copy()

    def _add_tool_calls(self, calls: List[Dict[str, Any]]) -> None:
        """Add tool call records to this node.

        Use when new tool calls are made during the conversation.

        Parameters:
            calls (List[Dict[str, Any]]): List of tool call records to add
        """
        self.tool_calls.extend(calls)

    def _add_tool_results(self, results: List[Dict[str, Any]]) -> None:
        """Add tool execution results to this node.

        Use when tool execution results are received and need to be recorded.
        Automatically synchronizes results with sibling nodes. A result replaces an
        earlier one for the same call.

        Parameters:
            results (List[Dict[str, Any]]): List of tool result records to add

        Side Effects:
            - Updates this node's tool_results
            - Synchronizes results across sibling nodes
        """

        def make_hash(result):
            """Create hash of result for deduplication."""
            result_str = str(sorted(result.items()))
            return hashlib.md5(result_str.encode(), usedforsecurity=False).hexdigest()

        new_ids = {_result_id(r) for r in results} - {None}
        existing_dict = {make_hash(r): r for r in self.tool_results if _result_id(r) not in new_ids}
        new_dict = {make_hash(r): r for r in results}
        merged_dict = {**existing_dict, **new_dict}
        self.tool_results = list(merged_dict.values())
        self._sync_tool_context()

    def _find_root(self) -> "ConversationNode":
        """Navigate to the root node of the conversation tree.

        Use when you need to access the starting point of the conversation.

        Returns:
            ConversationNode: The root node of the conversation tree
        """
        current = self
        while current.parent is not None:
            current = current.parent
        return current

    def __deepcopy__(self, memo: Dict[int, Any]) -> "ConversationNode":
        """Copy the whole tree this node belongs to, without recursing per node.

        The default deepcopy follows parent and replies links recursively, several stack
        frames per message, so long conversations hit the recursion limit (issue #226).
        Here every node linked to this one, through parents or replies, is copied in a
        loop and linked up afterwards.

        Returns:
            ConversationNode: The copy of this node, inside a copy of the whole tree
        """
        if id(self) in memo:
            return memo[id(self)]
        # Follow parent and reply links from this node, not just replies from the root:
        # remove_context can drop a branch from its parent's replies while the cursor
        # in it keeps its parent chain, and that node must still be copied.
        nodes: List[ConversationNode] = []
        seen = {id(self)}
        stack = [self]
        while stack:
            node = stack.pop()
            nodes.append(node)
            linked = list(node.replies)
            if node.parent is not None:
                linked.append(node.parent)
            for other in linked:
                if id(other) not in seen:
                    seen.add(id(other))
                    stack.append(other)
        for node in nodes:
            memo[id(node)] = node.__class__.__new__(node.__class__)
        for node in nodes:
            new_node = memo[id(node)]
            for key, value in node.__dict__.items():
                if key == "parent":
                    new_node.parent = None if value is None else memo[id(value)]
                elif key == "replies":
                    new_node.replies = [memo[id(reply)] for reply in value]
                else:
                    new_node.__dict__[key] = copy.deepcopy(value, memo)
        return memo[id(self)]

    def _path_from_root(self) -> List[int]:
        """Return the reply indices that lead from the root to this node.

        Saved alongside the tree so load() can put the cursor back on this node,
        even when it isn't the last-reply leaf (e.g. branch_self branches were grafted
        below it).
        """
        path: List[int] = []
        node = self
        while node.parent is not None:
            path.append(next(i for i, reply in enumerate(node.parent.replies) if reply is node))
            node = node.parent
        path.reverse()
        return path

    def _follow_path(self, path: Any) -> Optional["ConversationNode"]:
        """Walk reply indices down from this node; None if the path doesn't fit the tree."""
        if not isinstance(path, list):
            return None
        node = self
        for index in path:
            if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(node.replies):
                return None
            node = node.replies[index]
        return node

    def _root_dict(self) -> Dict[str, Any]:
        """Convert the entire conversation tree to a dictionary.

        Use when serializing the complete conversation for saving or transmission.
        Starts from the root node and includes all branches.

        Returns:
            Dict[str, Any]: Dictionary representation of the complete conversation tree
        """
        root = self._find_root()
        return root._to_dict_recursive()

    def _to_dict_recursive(self) -> Dict[str, Any]:
        """Recursively convert this node and all its replies to a dictionary.

        Use when you need to serialize a subtree of the conversation.

        Returns:
            Dict[str, Any]: Dictionary containing this node and all its descendants
        """
        result = self._to_dict_self()
        if self.replies:
            result["replies"] = [reply._to_dict_recursive() for reply in self.replies]
        return result

    def _to_dict_self(self) -> Dict[str, Any]:
        """Convert just this node to a dictionary.

        Use when serializing a single conversation node.
        Omits replies, parent references, and callable attributes.

        Returns:
            Dict[str, Any]: Dictionary containing this node's attributes

        Note:
            Only serializes basic types (str, int, float, bool, list, dict)
            and converts other types to strings.
        """
        result = {}
        for k in dir(self):
            if not k.startswith("_") and k not in {"parent", "replies"} and (not callable(getattr(self, k))):
                value = getattr(self, k)
                if isinstance(value, (str, int, float, bool, list, dict, type(None))):
                    result[k] = value
                else:
                    result[k] = str(value)
        result["node_class"] = self.__class__.__name__
        return result

    def _build_messages(self) -> List[Dict[str, Any]]:
        """Build a chronological list of messages from root to this node.

        Use when you need to construct the conversation history for an LLM API call.
        Includes tool calls and results in each message where present.

        Returns:
            List[Dict[str, Any]]: List of message dictionaries, each containing:
                - role: The message sender's role
                - content: The message text
                - tool_calls: (optional) List of tool calls made
                - tool_results: (optional) List of tool execution results

        Note:
            Empty root nodes are excluded from the message list.
        """
        node = self
        if node._is_empty():
            return []
        conversation_list_dict = []
        while node:
            if not node._is_empty():
                entry = {"role": node.role, "content": node.content}
                if node.tool_calls is not None:
                    entry["tool_calls"] = node.tool_calls
                if node.tool_results is not None:
                    entry["tool_results"] = node.tool_results
                conversation_list_dict = [entry] + conversation_list_dict
            node = node.parent
        return conversation_list_dict

    @classmethod
    def _from_dict(cls, data: Dict[str, Any]) -> "ConversationNode":
        reply_data = data.pop("replies", [])
        node_class = Engines.get_conversation_node_class(data.pop("node_class", cls.__name__))
        node = node_class(**data)
        for reply in reply_data:
            reply_node = cls._from_dict(reply)
            reply_node.parent = node
            node.replies.append(reply_node)
        return node

    def _node_count(self) -> int:
        """Count total nodes in the tree from this node.

        Returns:
            int: Total number of nodes including this one and all descendants
        """
        count = 1
        for reply in self.replies:
            count += reply._node_count()
        return count

    def _is_valid_conversation_position(self) -> bool:
        """
        Validate that this node position would create a valid message sequence for the API.

        For APIs like Anthropic, the last message cannot be an assistant message with tool_calls
        without a following user message with tool_results.

        Returns:
            bool: True if this position creates a valid message sequence, False otherwise
        """
        if self.role != "assistant":
            return True

        # Check if this assistant node has tool_calls
        if not self.tool_calls:
            return True

        # If it has tool_calls, there must be at least one reply (user with tool_results)
        # Otherwise, the message sequence would be invalid
        if not self.replies:
            return False

        # Check if any reply is a user node with tool_results
        has_tool_result_reply = any(reply.role == "user" and reply.tool_results for reply in self.replies)

        return has_tool_result_reply

    def _find_valid_conversation_position(self) -> "ConversationNode":
        """
        Find the nearest valid conversation position from this node.

        If this node is invalid (assistant with tool_calls but no tool_result reply),
        move forward to include the tool_result, or backward to before the tool_calls.

        Returns:
            ConversationNode: A valid conversation node (may be self if already valid)
        """
        if self._is_valid_conversation_position():
            return self

        # Node is invalid - it's an assistant with tool_calls but no replies with tool_results
        # Strategy: Move forward to the first reply that has tool_results
        if self.replies:
            for reply in self.replies:
                if reply.role == "user" and reply.tool_results:
                    # Move to the first assistant reply after this user node
                    if reply.replies:
                        return reply.replies[0]
                    # If no assistant reply yet, stay at the user node
                    return reply

        # If we can't move forward, move backward to before the tool_calls
        if self.parent:
            return self.parent

        # Last resort: return self as-is
        return self


@dataclass
class ModuleContext:
    """Context container for module-level tool preservation.

    Stores all necessary information to reconstruct a module and its tools,
    including source code, namespace, and execution environment.

    Attributes:
        name (str): The module's name
        source (str): The module's complete source code
        file_path (str): Original file path or generated path for dynamic modules
        namespace (ModuleType): The module's execution namespace
        code_hash (str): Hash of the source code for version checking
    """

    name: str
    source: str
    file_path: str
    namespace: ModuleType
    code_hash: str


class ToolHandlerError(Exception):
    """Base exception class for ToolHandler errors.

    Use as a base class for all tool-related exceptions to allow
    specific error handling for tool operations.
    """


class ToolNotFoundError(ToolHandlerError):
    """Raised when a requested tool is not available.

    Use when attempting to use a tool that hasn't been registered
    with the ToolHandler.
    """


class ModuleLoadError(ToolHandlerError):
    """Raised when a module cannot be loaded for tool extraction.

    Use when there are issues loading a module's source code,
    executing it in a new namespace, or extracting its tools.
    """


_GLOBAL_READ_OPCODES = frozenset({"LOAD_GLOBAL", "LOAD_NAME", "LOAD_FROM_DICT_OR_GLOBALS"})


def _globals_read_by_local_functions(namespace: Dict[str, Any]) -> FrozenSet[str]:
    """Global names read by functions defined in this namespace (nested code included).

    Only real global loads count. co_names also lists attribute and method names, so with it
    a tool calling DATA.items() would "read" an unrelated global named items.
    """
    names = set()

    def visit(code: types.CodeType) -> None:
        for instruction in dis.get_instructions(code):
            if instruction.opname in _GLOBAL_READ_OPCODES and isinstance(instruction.argval, str):
                names.add(instruction.argval)
        for const in code.co_consts:
            if isinstance(const, types.CodeType):
                visit(const)

    for obj in list(namespace.values()):
        try:
            target = inspect.unwrap(obj) if callable(obj) else obj
        except ValueError:  # wrapper cycle
            target = obj
        code = getattr(target, "__code__", None)
        if isinstance(code, types.CodeType) and getattr(target, "__globals__", None) is namespace:
            visit(code)
    return frozenset(names)


@functools.lru_cache(maxsize=64)
def _locally_defined_names(source: str) -> FrozenSet[str]:
    """Names bound by top-level def/class statements in source (decorated ones included).

    Imports and re-exports are not definitions, so they are not in the set.
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, TypeError):
        return frozenset()
    return frozenset(
        node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    )


def _defined_in(obj: Any, namespace: Dict[str, Any], name: Optional[str] = None, source: Optional[str] = None) -> bool:
    """True if obj was created by code run in this module namespace, not imported into it.

    Only such objects may be tagged with that module's __module_context__. Tagging an
    imported object (e.g. bots.tools.code_tools.view pulled into a tool module) would
    mutate the real, process-wide object, and a later add_tool() of it would trust the
    stale tag and never record the module the save needs.

    When the module source is given, a top-level def/class of that name counts as local
    even if an imported decorator replaced it with a wrapper that has no __wrapped__
    (its globals then point at the decorator's module).
    """
    if name is not None and source is not None and name in _locally_defined_names(source):
        return namespace.get(name) is obj
    target = inspect.unwrap(obj) if callable(obj) else obj
    globals_ = getattr(target, "__globals__", None)
    if globals_ is not None:
        return globals_ is namespace
    module_name = namespace.get("__name__")
    return module_name is not None and getattr(target, "__module__", None) == module_name


class ToolHandler(ABC):
    """Abstract base class for managing bot tool operations.

    ToolHandler provides a complete system for:
    - Registering Python functions as bot tools
    - Preserving tool context and dependencies
    - Managing tool execution and results
    - Serializing and deserializing tool state

    The class supports both individual function tools and complete module imports,
    preserving all necessary context for tool operation across bot save/load cycles.

    Attributes:
        tools (List[Dict[str, Any]]): Registered tool schemas
        function_map (Dict[str, Callable]): Mapping of tool names to functions
        requests (List[Dict[str, Any]]): Pending tool execution requests
        results (List[Dict[str, Any]]): Results from tool executions
        modules (Dict[str, ModuleContext]): Module contexts for imported tools

    Example:
        ```python
        class MyToolHandler(ToolHandler):
            # Implement abstract methods...
            pass

        handler = MyToolHandler()
        handler.add_tools(my_module)
        ```
    """

    def __init__(self):
        self.tools: List[Dict[str, Any]] = []
        self.function_map: Dict[str, Callable] = {}
        self.requests: List[Dict[str, Any]] = []
        self.results: List[Dict[str, Any]] = []
        self.modules: Dict[str, ModuleContext] = {}
        self.tool_registry: Dict[str, Dict[str, Any]] = {}  # For lazy-loading tools
        self._recorded: Dict[int, Dict[str, Any]] = {}  # results by request index during exec_requests
        # (requests, recorded) of each exec_requests call still running, innermost last, and
        # of the last one that finished. A tool can call bot.respond() and so run a nested
        # exec_requests on this handler; these pairs let Ctrl+C recovery use the interrupted
        # execution's own records, not the ones the nested run left in self.requests/_recorded.
        self._active_executions: List[Tuple[List[Dict[str, Any]], Dict[int, Dict[str, Any]]]] = []
        self._last_execution: Optional[Tuple[List[Dict[str, Any]], Dict[int, Dict[str, Any]]]] = None

    @staticmethod
    def _clean_decorator_source(source):
        """Clean decorator source by parsing the source file and extracting the
        decorator function."""
        frame = inspect.currentframe()
        try:
            while frame:
                frame_info = inspect.getframeinfo(frame)
                if frame_info.filename.endswith(".py") and "test_" in frame_info.filename:
                    test_file = frame_info.filename
                    try:
                        with open(test_file, "r", encoding="utf-8") as f:
                            file_content = f.read()
                        tree = ast.parse(file_content)
                        source_lines = source.strip().split("\n")
                        decorator_name = None
                        for line in source_lines:
                            if line.strip().startswith("def ") and "(" in line:
                                func_line = line.strip()
                                decorator_name = func_line[4 : func_line.index("(")].strip()
                                break
                        if decorator_name:
                            for node in ast.walk(tree):
                                if isinstance(node, ast.FunctionDef) and node.name == decorator_name:
                                    cleaned = _py_ast_to_source(node)
                                    return cleaned
                    except Exception:
                        break
                frame = frame.f_back
        finally:
            del frame
        cleaned = textwrap.dedent(source).strip()
        return cleaned

    @staticmethod
    def _clean_function_source(source):
        """Clean function source using AST parsing and regeneration."""
        try:
            tree = ast.parse(source)
            cleaned = _py_ast_to_source(tree)
            return cleaned
        except SyntaxError:
            import textwrap

            cleaned = textwrap.dedent(source).strip()
            return cleaned

    @abstractmethod
    def generate_tool_schema(self, func: Callable) -> Dict[str, Any]:
        """Generate the tool schema for the bot's api. Must be implemented per provider.

        Use to create a consistent tool description that the LLM can understand.
        Must extract relevant information from the function's signature and docstring.

        Parameters:
            func (Callable): The function to generate a schema for

        Returns:
            Dict[str, Any]: Schema describing the tool's:
                - name and description
                - parameters and their types
                - return value format
                - usage instructions

        Example Schema:
            {
                "name": "calculate_area",
                "description": "Calculate the area of a circle",
                "parameters": {
                    "radius": {"type": "float", "description": "Circle radius"}
                },
                "returns": "float: The calculated area"
            }
        """
        raise NotImplementedError("You must implement this method in a subclass")

    @abstractmethod
    def generate_request_schema(self, response: Any) -> List[Dict[str, Any]]:
        """Extract tool requests from an LLM response. Must be implemented per provider.

        Use to parse the LLM's response and identify any tool usage requests.
        Multiple tool requests may be present in a single response.

        Parameters:
            response (Any): Raw response from the LLM service

        Returns:
            List[Dict[str, Any]]: List of parsed tool request schemas, each containing:
                - Specific requirements per provider

        Example:
            ```python
            response = llm_service.get_response()
            requests = handler.generate_request_schema(response)
            # [{"name": "view_file", "parameters": {"path": "main.py"}}, ...]
            ```
        """
        raise NotImplementedError("You must implement this method in a subclass")

    @abstractmethod
    def tool_name_and_input(self, request_schema: Dict[str, Any]) -> Tuple[Optional[str], Dict[str, Any]]:
        """Extract tool name and parameters from a request schema. Must be implemented per provider.

        Use to parse a tool request into components that can be used for execution.
        Validates and prepares the input parameters for the tool function.

        Parameters:
            request_schema (Dict[str, Any]): The request schema to parse

        Returns:
            Tuple[Optional[str], Dict[str, Any]]:
                - Tool name (or None if request should be skipped)
                - Dictionary of prepared input parameters

        Example:
            ```python
            name, params = handler.tool_name_and_input({
                "name": "calculate_area",
                "parameters": {"radius": "5.0"}
            })
            if name:
                result = handler.function_map[name](**params)
            ```
        """
        raise NotImplementedError("You must implement this method in a subclass")

    @abstractmethod
    def generate_response_schema(self, request: Dict[str, Any], tool_output_kwargs: Dict[str, Any]) -> Dict[str, Any]:
        """Generate a response schema from tool execution results. Must be implemented per provider.

        Use to format tool output in a way the LLM can understand and process.
        Maintains connection between request and response through request metadata.

        Parameters:
            request (Dict[str, Any]): The original request schema
            tool_output_kwargs (Dict[str, Any]): The tool's execution results

        Returns:
            Dict[str, Any]: Formatted response schema containing:
                - Specific Schema for provider

        Example:
            ```python
            result = tool_func(**params)
            response = handler.generate_response_schema(request, result)
            # {"tool_name": "view_file", "status": "success", "content": "file contents..."}
            ```
        """
        raise NotImplementedError("You must implement this method in a subclass")

    def _cancellation_results(self, requests: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Error results for tool calls that Ctrl+C stopped or kept from running.

        Built from each request's identity only: arguments are not parsed, because a
        call with unparseable arguments still needs an answer, and an exception here
        would replace the KeyboardInterrupt being handled.
        """
        cancelled = []
        for request_schema in requests:
            if not request_schema:
                continue
            try:
                tool_name, _ = self.tool_name_and_input(request_schema)
            except Exception:
                tool_name = ""  # arguments don't parse; the call is still answered
            if tool_name is None:
                continue  # exec_requests skips these too, so they never get a result
            try:
                cancelled.append(self.generate_error_schema(request_schema, "Cancelled by user (Ctrl+C)"))
            except Exception:
                pass
        return cancelled

    def _merge_cancellations(
        self, requests: List[Dict[str, Any]], recorded: Dict[int, Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Results in request order: the recorded ones, and a cancellation for every other call."""
        results: List[Dict[str, Any]] = []
        for index, request_schema in enumerate(requests):
            if index in recorded:
                results.append(recorded[index])
            else:
                results.extend(self._cancellation_results([request_schema]))
        return results

    @abstractmethod
    def generate_error_schema(self, request_schema: Dict[str, Any], error_msg: str) -> Dict[str, Any]:
        """Generate an error response schema. Must be implemented per provider.

        Use to format error messages in a way the LLM can understand and handle appropriately.
        Should maintain consistency with successful response schemas.

        Parameters:
            request_schema (Dict[str, Any]): The request that caused the error
            error_msg (str): The error message to include

        Returns:
            Dict[str, Any]: Error response schema containing:
                - Required schema per provider

        Example:
            ```python
            try:
                result = tool_func(**params)
            except Exception as e:
                error = handler.generate_error_schema(request, str(e))
                # {"status": "error", "message": "File not found", "type": "FileNotFoundError"}
            ```
        """

    def extract_requests(self, response: Any) -> List[Dict[str, Any]]:
        """Extract and parse tool requests from an LLM response.

        Use when you need to identify and process tool usage requests
        from a raw LLM response.

        Parameters:
            response (Any): The raw response from the LLM service

        Returns:
            List[Dict[str, Any]]: List of parsed request schemas

        Side Effects:
            - Clears existing self.requests
            - Sets self.requests to the newly parsed requests

        Example:
            ```python
            requests = handler.extract_requests(llm_response)
            # [{"name": "view_file", "parameters": {...}}, ...]
            ```
        """
        self.requests = self.generate_request_schema(response)
        return self.requests

    def _metrics_bot_id(self) -> Optional[str]:
        """bot_id of the bot that owns this handler, for per-bot metrics (None if not set)."""
        return _metrics_bot_id(getattr(self, "bot", None))

    def _tool_tracing_enabled(self) -> bool:
        """Whether exec_requests creates spans (tools.execute_all and one per tool).

        A handler that belongs to a bot follows that bot's tracing setting, so a bot built
        with enable_tracing=False emits no spans at all. A handler without a bot follows the
        global tracing configuration.
        """
        if not (TRACING_AVAILABLE and tracer):
            return False
        bot = getattr(self, "bot", None)
        if bot is None:
            return True
        return bool(getattr(bot, "_tracing_enabled", True))

    def exec_requests_for(self, calls_node: "ConversationNode") -> List[Dict[str, Any]]:
        """Run the pending requests and attach a result for every call to calls_node.

        Use this instead of exec_requests() followed by _add_tool_results(): it leaves no
        point at which Ctrl+C can strike after the tools ran but before their results are on
        the conversation. Whenever KeyboardInterrupt arrives (before the first tool, between
        tools, or while the results are being stored), the node ends up with the results of
        the tools that finished and a cancellation for every other call; then the interrupt
        is raised again. The results go to calls_node, the node that holds the calls, even if
        a tool (e.g. branch_self) moved the bot's cursor.

        Returns:
            List[Dict[str, Any]]: the results, as exec_requests() returns them.
        """
        try:
            results = self.exec_requests()
            calls_node._add_tool_results(results)
            return results
        except KeyboardInterrupt:
            self.store_interrupted_results(calls_node)
            raise

    def store_interrupted_results(self, calls_node: "ConversationNode") -> None:
        """After Ctrl+C, make sure every tool call on calls_node has a result.

        Finished tools keep their results; every other call gets a cancellation. Storing is
        idempotent (results are de-duplicated on the node), so it is safe to call when some
        or all results are already there. A second Ctrl+C during the storing itself is held
        back until the results are stored, then raised.
        """
        pending_interrupt: Optional[KeyboardInterrupt] = None
        for _ in range(3):
            try:
                execution = self._execution_for(calls_node)
                if execution is not None:
                    # The interrupted execution's own records. A nested respond() inside one of
                    # its tools may have replaced self.requests and self._recorded since.
                    requests, recorded = execution
                    results = self._merge_cancellations(requests, recorded)
                else:
                    recorded = getattr(self, "_recorded", None) or {}
                    if self.results and not recorded:
                        # A handler whose exec_requests keeps no per-index record: trust its results
                        results = self.results
                    else:
                        # Nothing ran yet (all cancelled), or a handler that keeps no execution pairs
                        results = self._merge_cancellations(self.requests, recorded)
                self.results = results
                if results and calls_node is not None and calls_node.tool_calls:
                    calls_node._add_tool_results(results)
                break
            except KeyboardInterrupt as again:
                pending_interrupt = again
        if pending_interrupt is not None:
            raise pending_interrupt

    def _execution_for(
        self, calls_node: Optional["ConversationNode"]
    ) -> Optional[Tuple[List[Dict[str, Any]], Dict[int, Dict[str, Any]]]]:
        """The (requests, recorded) pair of the exec_requests run for calls_node's tool calls.

        Running executions are searched innermost first, then the last finished one. A pair
        belongs to the node when its requests are the node's own call records (the node holds
        the same dicts, see ConversationNode._add_tool_calls). Returns None if no run matches,
        e.g. when Ctrl+C struck before the tools started.
        """
        calls = getattr(calls_node, "tool_calls", None) or []
        if not calls:
            return None
        call_ids = {id(call) for call in calls}
        candidates = list(reversed(getattr(self, "_active_executions", None) or []))
        last = getattr(self, "_last_execution", None)
        if last is not None:
            candidates.append(last)
        for requests, recorded in candidates:
            if requests and all(id(request) in call_ids for request in requests):
                return requests, recorded
        return None

    def exec_requests(self) -> List[Dict[str, Any]]:
        """Execute pending tool requests and generate results.

        Use when you need to process all pending tool requests that have been
        extracted from an LLM response. Handles execution, error handling,
        and result formatting.

        Returns:
            List[Dict[str, Any]]: List of result schemas, each containing:
                - Tool execution results or error information
                - Status of the execution
                - Any relevant metadata

        Side Effects:
            - Executes tool functions with provided parameters
            - Updates self.results with execution results
            - May produce tool-specific side effects (file operations, etc.)

        Raises:
            ToolNotFoundError: If a requested tool is not available
            TypeError: If tool arguments are invalid
            Exception: For other tool execution errors

        Example:
            ```python
            handler.extract_requests(response)
            results = handler.exec_requests()
            # [{"status": "success", "content": "file contents..."}, ...]
            ```
        """
        requests = self.requests
        # Results by request index, kept while the tools run. If Ctrl+C arrives after the loop
        # but before the results are stored, store_interrupted_results() can still rebuild the
        # full result list from it.
        recorded: Dict[int, Dict[str, Any]] = {}
        self._recorded = recorded
        # Register this run, so recovery finds its records even if a tool runs a nested
        # exec_requests on this handler (a tool calling bot.respond()).
        execution = (requests, recorded)
        active = self.__dict__.setdefault("_active_executions", [])
        active.append(execution)
        try:
            return self._run_requests(requests, recorded)
        finally:
            for position in range(len(active) - 1, -1, -1):
                if active[position] is execution:
                    del active[position]
                    break
            self._last_execution = execution

    def _parse_request(
        self, request: Dict[str, Any], index: int, recorded: Dict[int, Dict[str, Any]]
    ) -> Tuple[Optional[str], Dict[str, Any]]:
        """The request's tool name and arguments, or (None, {}) after recording an error result.

        A model can send arguments that do not parse (OpenAI sends them as JSON text). That
        fails this call only, so the other calls keep their results and the model can retry.
        """
        try:
            return self.tool_name_and_input(request)
        except Exception as e:
            recorded[index] = self.generate_error_schema(request, f"Invalid arguments for a tool call: {e}")
            return None, {}

    def _run_requests(self, requests: List[Dict[str, Any]], recorded: Dict[int, Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Run requests in order, storing each result in recorded[index] as it finishes.

        The body of exec_requests(). On Ctrl+C it sets self.results to the finished results
        plus a cancellation for every other call, then lets the interrupt through.
        """
        results = []

        # Tool spans follow the owning bot's tracing setting (enable_tracing=False: no spans)
        if self._tool_tracing_enabled():
            with tracer.start_as_current_span("tools.execute_all") as span:
                span.set_attribute("tool.count", len(requests))
                try:
                    for index, request_schema in enumerate(requests):
                        tool_name, input_kwargs = self._parse_request(request_schema, index, recorded)
                        if tool_name is None:
                            continue

                        with tracer.start_as_current_span(f"tool.{tool_name}") as tool_span:
                            tool_span.set_attribute("tool.name", tool_name)

                            # Invoke on_tool_start callback
                            if hasattr(self, "bot") and self.bot and hasattr(self.bot, "callbacks") and self.bot.callbacks:
                                try:
                                    self.bot.callbacks.on_tool_start(
                                        tool_name, metadata={"request": request_schema, "tool_args": input_kwargs}
                                    )
                                except Exception:
                                    pass

                            import time

                            tool_start_time = time.time()

                            try:
                                if tool_name not in self.function_map:
                                    raise ToolNotFoundError(f"Tool '{tool_name}' not found in function map")
                                func = self.function_map[tool_name]

                                # Inject _bot parameter if function signature includes it
                                sig = inspect.signature(func)
                                if "_bot" in sig.parameters:
                                    # Create a copy to avoid modifying the original kwargs
                                    call_kwargs = input_kwargs.copy()
                                    call_kwargs["_bot"] = getattr(self, "bot", None)
                                    output_kwargs = func(**call_kwargs)
                                else:
                                    output_kwargs = func(**input_kwargs)

                                response_schema = self.generate_response_schema(request_schema, output_kwargs)

                                recorded[index] = response_schema

                                # Record metrics for successful tool execution
                                tool_duration = time.time() - tool_start_time
                                if METRICS_AVAILABLE and metrics:
                                    try:
                                        metrics.record_tool_execution(
                                            tool_duration, tool_name, success=True, bot_id=self._metrics_bot_id()
                                        )
                                    except Exception:
                                        pass

                                # Invoke on_tool_complete callback
                                if hasattr(self, "bot") and self.bot and hasattr(self.bot, "callbacks") and self.bot.callbacks:
                                    try:
                                        self.bot.callbacks.on_tool_complete(
                                            tool_name, output_kwargs, metadata={"duration": tool_duration}
                                        )
                                    except Exception:
                                        pass

                                tool_span.set_attribute("tool.status", "success")
                                if isinstance(output_kwargs, str):
                                    tool_span.set_attribute("tool.result_length", len(output_kwargs))
                            except ToolNotFoundError as e:
                                error_msg = "Error: Tool not found.\n\n" + str(e)
                                response_schema = self.generate_error_schema(request_schema, error_msg)
                                recorded[index] = response_schema

                                # Record error metrics
                                tool_duration = time.time() - tool_start_time
                                if METRICS_AVAILABLE and metrics:
                                    try:
                                        metrics.record_tool_execution(
                                            tool_duration, tool_name, success=False, bot_id=self._metrics_bot_id()
                                        )
                                        metrics.record_tool_failure(
                                            tool_name, "ToolNotFoundError", bot_id=self._metrics_bot_id()
                                        )
                                    except Exception:
                                        pass

                                # Invoke on_tool_error callback
                                if hasattr(self, "bot") and self.bot and hasattr(self.bot, "callbacks") and self.bot.callbacks:
                                    try:
                                        self.bot.callbacks.on_tool_error(tool_name, e, metadata={"duration": tool_duration})
                                    except Exception:
                                        pass

                                tool_span.set_attribute("tool.status", "error")
                                tool_span.set_attribute("tool.error_type", "ToolNotFoundError")
                                tool_span.record_exception(e)
                            except TypeError as e:
                                error_msg = f"Invalid arguments for tool '{tool_name}': {str(e)}"
                                response_schema = self.generate_error_schema(request_schema, error_msg)
                                recorded[index] = response_schema

                                # Record error metrics
                                tool_duration = time.time() - tool_start_time
                                if METRICS_AVAILABLE and metrics:
                                    try:
                                        metrics.record_tool_execution(
                                            tool_duration, tool_name, success=False, bot_id=self._metrics_bot_id()
                                        )
                                        metrics.record_tool_failure(tool_name, "TypeError", bot_id=self._metrics_bot_id())
                                    except Exception:
                                        pass

                                # Invoke on_tool_error callback
                                if hasattr(self, "bot") and self.bot and hasattr(self.bot, "callbacks") and self.bot.callbacks:
                                    try:
                                        self.bot.callbacks.on_tool_error(tool_name, e, metadata={"duration": tool_duration})
                                    except Exception:
                                        pass

                                tool_span.set_attribute("tool.status", "error")
                                tool_span.set_attribute("tool.error_type", "TypeError")
                                tool_span.record_exception(e)
                            except Exception as e:
                                error_msg = f"Unexpected error while executing tool '{tool_name}': {str(e)}"
                                response_schema = self.generate_error_schema(request_schema, error_msg)
                                recorded[index] = response_schema

                                # Record error metrics
                                tool_duration = time.time() - tool_start_time
                                if METRICS_AVAILABLE and metrics:
                                    try:
                                        metrics.record_tool_execution(
                                            tool_duration, tool_name, success=False, bot_id=self._metrics_bot_id()
                                        )
                                        metrics.record_tool_failure(tool_name, type(e).__name__, bot_id=self._metrics_bot_id())
                                    except Exception:
                                        pass

                                # Invoke on_tool_error callback
                                if hasattr(self, "bot") and self.bot and hasattr(self.bot, "callbacks") and self.bot.callbacks:
                                    try:
                                        self.bot.callbacks.on_tool_error(tool_name, e, metadata={"duration": tool_duration})
                                    except Exception:
                                        pass

                                tool_span.set_attribute("tool.status", "error")
                                tool_span.set_attribute("tool.error_type", type(e).__name__)
                                tool_span.record_exception(e)
                except KeyboardInterrupt:
                    # Ctrl+C: keep every result already recorded (a tool that finished keeps its
                    # outcome even if a callback was interrupted), answer every other call with a
                    # cancellation without running it, then let Ctrl+C through. recorded[index] is
                    # a single store, so a call is either answered there or cancelled here, never both.
                    results = self._merge_cancellations(requests, recorded)
                    self.results = results
                    raise

                results = [recorded[i] for i in sorted(recorded)]

                self.results = results
                return results
        else:
            # Non-tracing path
            try:
                for index, request_schema in enumerate(requests):
                    tool_name, input_kwargs = self._parse_request(request_schema, index, recorded)
                    if tool_name is None:
                        continue

                    # Invoke on_tool_start callback
                    if hasattr(self, "bot") and self.bot and hasattr(self.bot, "callbacks") and self.bot.callbacks:
                        try:
                            self.bot.callbacks.on_tool_start(
                                tool_name, metadata={"request": request_schema, "tool_args": input_kwargs}
                            )
                        except Exception:
                            pass

                    import time

                    tool_start_time = time.time()

                    try:
                        if tool_name not in self.function_map:
                            raise ToolNotFoundError(f"Tool '{tool_name}' not found in function map")
                        func = self.function_map[tool_name]

                        # Inject _bot parameter if function signature includes it
                        sig = inspect.signature(func)
                        if "_bot" in sig.parameters:
                            # Create a copy to avoid modifying the original kwargs
                            call_kwargs = input_kwargs.copy()
                            call_kwargs["_bot"] = getattr(self, "bot", None)
                            output_kwargs = func(**call_kwargs)
                        else:
                            output_kwargs = func(**input_kwargs)

                        response_schema = self.generate_response_schema(request_schema, output_kwargs)

                        recorded[index] = response_schema

                        # Record metrics for successful tool execution
                        tool_duration = time.time() - tool_start_time
                        if METRICS_AVAILABLE and metrics:
                            try:
                                metrics.record_tool_execution(
                                    tool_duration, tool_name, success=True, bot_id=self._metrics_bot_id()
                                )
                            except Exception:
                                pass

                        # Invoke on_tool_complete callback
                        if hasattr(self, "bot") and self.bot and hasattr(self.bot, "callbacks") and self.bot.callbacks:
                            try:
                                self.bot.callbacks.on_tool_complete(
                                    tool_name, output_kwargs, metadata={"duration": tool_duration}
                                )
                            except Exception:
                                pass

                    except ToolNotFoundError as e:
                        error_msg = "Error: Tool not found.\n\n" + str(e)
                        response_schema = self.generate_error_schema(request_schema, error_msg)
                        recorded[index] = response_schema

                        # Record error metrics
                        tool_duration = time.time() - tool_start_time
                        if METRICS_AVAILABLE and metrics:
                            try:
                                metrics.record_tool_execution(
                                    tool_duration, tool_name, success=False, bot_id=self._metrics_bot_id()
                                )
                                metrics.record_tool_failure(tool_name, "ToolNotFoundError", bot_id=self._metrics_bot_id())
                            except Exception:
                                pass

                        # Invoke on_tool_error callback
                        if hasattr(self, "bot") and self.bot and hasattr(self.bot, "callbacks") and self.bot.callbacks:
                            try:
                                self.bot.callbacks.on_tool_error(tool_name, e, metadata={"duration": tool_duration})
                            except Exception:
                                pass

                    except TypeError as e:
                        error_msg = f"Invalid arguments for tool '{tool_name}': {str(e)}"
                        response_schema = self.generate_error_schema(request_schema, error_msg)
                        recorded[index] = response_schema

                        # Record error metrics
                        tool_duration = time.time() - tool_start_time
                        if METRICS_AVAILABLE and metrics:
                            try:
                                metrics.record_tool_execution(
                                    tool_duration, tool_name, success=False, bot_id=self._metrics_bot_id()
                                )
                                metrics.record_tool_failure(tool_name, "TypeError", bot_id=self._metrics_bot_id())
                            except Exception:
                                pass

                        # Invoke on_tool_error callback
                        if hasattr(self, "bot") and self.bot and hasattr(self.bot, "callbacks") and self.bot.callbacks:
                            try:
                                self.bot.callbacks.on_tool_error(tool_name, e, metadata={"duration": tool_duration})
                            except Exception:
                                pass

                    except Exception as e:
                        error_msg = f"Unexpected error while executing tool '{tool_name}': {str(e)}"
                        response_schema = self.generate_error_schema(request_schema, error_msg)
                        recorded[index] = response_schema

                        # Record error metrics
                        tool_duration = time.time() - tool_start_time
                        if METRICS_AVAILABLE and metrics:
                            try:
                                metrics.record_tool_execution(
                                    tool_duration, tool_name, success=False, bot_id=self._metrics_bot_id()
                                )
                                metrics.record_tool_failure(tool_name, type(e).__name__, bot_id=self._metrics_bot_id())
                            except Exception:
                                pass

                        # Invoke on_tool_error callback
                        if hasattr(self, "bot") and self.bot and hasattr(self.bot, "callbacks") and self.bot.callbacks:
                            try:
                                self.bot.callbacks.on_tool_error(tool_name, e, metadata={"duration": tool_duration})
                            except Exception:
                                pass
            except KeyboardInterrupt:
                # Ctrl+C: keep every result already recorded (a tool that finished keeps its
                # outcome even if a callback was interrupted), answer every other call with a
                # cancellation without running it, then let Ctrl+C through. recorded[index] is
                # a single store, so a call is either answered there or cancelled here, never both.
                results = self._merge_cancellations(requests, recorded)
                self.results = results
                raise

            results = [recorded[i] for i in sorted(recorded)]

            self.results = results
            return results

    def _create_builtin_wrapper(self, func: Callable) -> str:
        """Create a wrapper function source code for built-in functions.

        Use when adding built-in Python functions as tools. Creates a wrapper
        that maintains proper type handling and module context.

        Parameters:
            func (Callable): The built-in function to wrap

        Returns:
            str: Source code for the wrapper function

        Note:
            - Automatically handles float conversion for numeric functions
            - Preserves original module context
            - Maintains function name and basic documentation
        """
        source = (
            f"def {func.__name__}(x):\n"
            f'    """Wrapper for built-in function {func.__name__} from {func.__module__}"""\n'
            f"    import {func.__module__}\n"
            f"    return {func.__module__}.{func.__name__}(float(x))\n"
        )
        return source

    def _create_dynamic_wrapper(self, func: Callable) -> str:
        """Create a wrapper function source code for dynamic or lambda functions.

        Use when adding functions that don't have accessible source code or
        are dynamically created.

        Parameters:
            func (Callable): The function to create a wrapper for

        Returns:
            str: Source code for the wrapper function

        Note:
            - Preserves function signature if available
            - Copies docstring if present
            - Creates self-contained implementation
            - Handles both normal and dynamic functions
        """
        import inspect

        # Get function signature
        sig = inspect.signature(func)

        # Create function header
        source = f"def {func.__name__}{sig}:\n"

        # Add docstring if present
        if func.__doc__:
            source += f'    """{func.__doc__}"""\n'

        # Try to reconstruct the function body
        if hasattr(func, "__code__"):
            try:
                # Try to get original source first
                body = inspect.getsource(func).split("\n", 1)[1]
                source += body
            except Exception:
                # If we can't get source, create a simple implementation
                # that raises an informative error
                # Create a wrapper that will be restored from serialized data during load
                # This wrapper will be replaced with the actual function when the bot is loaded
                source += f"    # Dynamic function {func.__name__} - will be restored from serialized data\n"
                source += f'    # Original signature: {inspect.signature(func) if hasattr(func, "__code__") else "unknown"}\n'
                source += (
                    f"    raise NotImplementedError(\"Dynamic function '{func.__name__}' not yet restored from save data\")\n"
                )
        else:
            source += "    pass\n"

        return source

    def _extract_annotation_names(self, source_code: str) -> set:
        """Extract all names used in type annotations from source code."""
        import ast
        import re

        annotation_names = set()
        try:
            tree = ast.parse(source_code)
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef):
                    for arg in node.args.args:
                        if arg.annotation:
                            annotation_names.update(self._extract_names_from_ast_node(arg.annotation))
                    if node.returns:
                        annotation_names.update(self._extract_names_from_ast_node(node.returns))
                elif isinstance(node, ast.AnnAssign):
                    if node.annotation:
                        annotation_names.update(self._extract_names_from_ast_node(node.annotation))
        except SyntaxError:
            patterns = [
                ":\\s*([A-Za-z_][A-Za-z0-9_]*)",
                "->\\s*([A-Za-z_][A-Za-z0-9_]*)",
                "\\[\\s*([A-Za-z_][A-Za-z0-9_]*)",
                ",\\s*([A-Za-z_][A-Za-z0-9_]*)",
            ]
            for pattern in patterns:
                matches = re.findall(pattern, source_code)
                annotation_names.update(matches)
        return annotation_names

    def _extract_names_from_ast_node(self, node) -> set:
        """Extract all names from an AST annotation node."""
        names = set()
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name):
                names.add(node.value.id)
        elif isinstance(node, ast.Subscript):
            names.update(self._extract_names_from_ast_node(node.value))
            if isinstance(node.slice, ast.Tuple):
                for elt in node.slice.elts:
                    names.update(self._extract_names_from_ast_node(elt))
            else:
                names.update(self._extract_names_from_ast_node(node.slice))
        elif hasattr(node, "elts"):
            for elt in node.elts:
                names.update(self._extract_names_from_ast_node(elt))
        return names

    def _capture_annotation_context(self, func: Callable, context: dict) -> None:
        """Capture all objects referenced in function annotations."""
        if not hasattr(func, "__globals__"):
            return
        try:
            source = inspect.getsource(func)
            annotation_names = self._extract_annotation_names(source)
            for name in annotation_names:
                if name in func.__globals__:
                    context[name] = func.__globals__[name]
        except (TypeError, OSError):
            if hasattr(func, "__annotations__") and func.__annotations__:
                for annotation in func.__annotations__.values():
                    if hasattr(annotation, "__name__"):
                        name = annotation.__name__
                        if name in func.__globals__:
                            context[name] = func.__globals__[name]

    def _build_function_context(self, func: Callable) -> dict:
        """Build the execution context for a function by capturing all necessary dependencies."""
        code = func.__code__
        names = code.co_names
        context = {name: func.__globals__[name] for name in names if name in func.__globals__}
        self._capture_annotation_context(func, context)
        for name, value in func.__globals__.items():
            if not name.startswith("__"):
                context[name] = value
        context = self._merge_with_original_module(func, context)
        for name, value in func.__globals__.items():
            if isinstance(value, types.ModuleType) or callable(value):
                context[name] = value
        return context

    def _merge_with_original_module(self, func: Callable, context: dict) -> dict:
        """Merge function context with its original module namespace."""
        import importlib

        try:
            original_module = importlib.import_module(func.__module__)
            for name, value in original_module.__dict__.items():
                if not name.startswith("__"):
                    context[name] = value
        except ImportError:
            pass
        try:
            original_module = importlib.import_module(func.__module__)
            for name, value in original_module.__dict__.items():
                if not name.startswith("__") and name not in context:
                    if callable(value) or isinstance(value, type):
                        context[name] = value
        except ImportError:
            pass
        return context

    def _capture_helper_functions(self, func: Callable, source: str, context: dict) -> str:
        """Capture helper functions that the main function depends on."""
        helper_functions_source = []
        try:
            import ast

            tree = ast.parse(source)
            function_calls = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    if isinstance(node.func, ast.Name):
                        function_calls.add(node.func.id)
            for func_name in function_calls:
                if func_name in context and callable(context[func_name]):
                    helper_func = context[func_name]
                    if (
                        hasattr(helper_func, "__module__")
                        and helper_func.__module__ == func.__module__
                        and func_name.startswith("_")
                        and (not inspect.isbuiltin(helper_func))
                    ):
                        try:
                            helper_source = inspect.getsource(helper_func)
                            helper_source = self._clean_function_source(helper_source)
                            helper_functions_source.append(helper_source)
                        except (TypeError, OSError):
                            pass
            if helper_functions_source:
                source = source + "\n\n" + "\n\n".join(helper_functions_source)
        except Exception:
            pass
        return source

    def _process_decorators(self, func: Callable, source: str, context: dict) -> str:
        """Process and capture decorator source code and dependencies."""
        import re

        decorator_matches = re.findall("@(\\w+)", source)
        for decorator_name in decorator_matches:
            if decorator_name in func.__globals__:
                context[decorator_name] = func.__globals__[decorator_name]
                source = self._capture_decorator_source(func.__globals__[decorator_name], source, context)
        missing_decorators = [name for name in decorator_matches if name not in func.__globals__]
        if missing_decorators:
            source = self._capture_local_decorators(missing_decorators, source, context)
        return source

    def _capture_decorator_source(self, decorator_func: Callable, source: str, context: dict) -> str:
        """Capture source code and dependencies for a specific decorator."""
        if not callable(decorator_func) or inspect.isbuiltin(decorator_func):
            return source
        try:
            decorator_source = inspect.getsource(decorator_func)
            self._capture_annotation_context(decorator_func, context)
            if hasattr(decorator_func, "__globals__"):
                for dec_name, dec_value in decorator_func.__globals__.items():
                    if not dec_name.startswith("__"):
                        if isinstance(dec_value, (int, float, str, bool, list, dict)):
                            context[dec_name] = dec_value
                        elif isinstance(dec_value, types.ModuleType):
                            context[dec_name] = dec_value
                        elif hasattr(dec_value, "__module__"):
                            context[dec_name] = dec_value
            decorator_source = self._handle_decorator_closures(decorator_func, decorator_source, context)
            source = self._clean_decorator_source(decorator_source) + "\n\n" + source
        except (TypeError, OSError):
            pass
        return source

    def _handle_decorator_closures(self, decorator_func: Callable, decorator_source: str, context: dict) -> str:
        """Handle closure variables for decorator functions."""
        if not (hasattr(decorator_func, "__closure__") and decorator_func.__closure__):
            return decorator_source
        freevars = decorator_func.__code__.co_freevars
        closure_defs = []
        for k, var_name in enumerate(freevars):
            if k < len(decorator_func.__closure__) and decorator_func.__closure__[k] is not None:
                try:
                    closure_value = decorator_func.__closure__[k].cell_contents
                    closure_defs.append(f"{var_name} = {repr(closure_value)}")
                    context[var_name] = closure_value
                except ValueError:
                    pass
        if closure_defs:
            decorator_source = "\n".join(closure_defs) + "\n\n" + decorator_source
        return decorator_source

    def _capture_local_decorators(self, missing_decorators: list, source: str, context: dict) -> str:
        """Capture locally-defined decorators from the call stack."""
        frame = inspect.currentframe()
        try:
            while frame:
                frame_locals = frame.f_locals
                for decorator_name in missing_decorators:
                    if decorator_name in frame_locals:
                        decorator_func = frame_locals[decorator_name]
                        if callable(decorator_func):
                            try:
                                decorator_source = inspect.getsource(decorator_func)
                                self._capture_annotation_context(decorator_func, context)
                                decorator_source = self._handle_decorator_closures(decorator_func, decorator_source, context)
                                source = self._clean_decorator_source(decorator_source) + "\n\n" + source
                            except (TypeError, OSError) as e:
                                print(f"DEBUG: Could not capture decorator {decorator_name}: {e}")
                frame = frame.f_back
        finally:
            del frame
        return source

    def add_tool(self, func: Callable) -> None:
        """Add a single Python function as a tool for LLM use.

        Use when you need to make an individual function available as a tool.
        Handles all necessary context preservation and function wrapping.
        If a tool with the same name already exists, it will be replaced.

        Parameters:
            func (Callable): The function to add as a tool

        Raises:
            ValueError: If tool schema generation fails
            TypeError: If function source cannot be accessed
            OSError: If there are issues accessing function source

        Side Effects:
            - Creates module context if none exists
            - Adds function to tool registry (or replaces existing)
            - Updates function map

        Example:
            ```python
            def calculate_area(radius: float) -> float:
                '''Calculate circle area. Use when...'''
                return 3.14159 * radius * radius

            handler.add_tool(calculate_area)
            ```

        Note:
            - Preserves function's full context including docstring
            - Creates wrappers for built-in and dynamic functions
            - Maintains all necessary dependencies
            - Replaces existing tool if one with same name exists
        """
        schema = self.generate_tool_schema(func)
        if not schema:
            raise ValueError("Schema undefined. ToolHandler.generate_tool_schema() may not be implemented.")
        if not hasattr(func, "__module_context__"):
            # Check if this is a dynamic function that we can't get source for
            try:
                # Try to get source - if this fails, it's a dynamic function
                inspect.getsource(func)
                # If we get here, we can get source, so process normally
                source, context = self._prepare_function_source_and_context(func)
                func = self._create_module_context_and_function(func, source, context)
            except (TypeError, OSError):
                # This is a dynamic function - store it directly without creating a wrapper
                # The serialization/deserialization will handle it during save/load
                pass  # Keep the original function as-is
        else:
            # A context made elsewhere (another handler, or a loaded bot) must also be
            # recorded here, or save() lists the tool under a module it never writes.
            module_context = func.__module_context__
            if module_context.file_path not in self.modules:
                self.modules[module_context.file_path] = module_context

        # Check if a tool with this name already exists and replace it
        tool_name = func.__name__
        existing_index = None
        for i, existing_schema in enumerate(self.tools):
            # Check the 'name' field - handle both Anthropic format (direct 'name')
            # and OpenAI format (nested in 'function')
            if "name" in existing_schema:
                # Anthropic/Gemini format
                schema_name = existing_schema["name"]
            elif "function" in existing_schema and "name" in existing_schema["function"]:
                # OpenAI format
                schema_name = existing_schema["function"]["name"]
            else:
                # Unknown format, skip
                continue

            if schema_name == tool_name:
                existing_index = i
                break

        if existing_index is not None:
            # Replace existing tool
            self.tools[existing_index] = schema
        else:
            # Add new tool
            self.tools.append(schema)

        self.function_map[func.__name__] = func

    def register_tool(self, func: Callable, module_path: str = None) -> None:
        """Add tool to registry without loading it into active tools.

        Parameters:
            func (Callable): The function to register
            module_path (str, optional): Path to the module containing the function
        """
        schema = self.generate_tool_schema(func)
        if not schema:
            raise ValueError("Schema undefined. ToolHandler.generate_tool_schema() may not be implemented.")

        tool_name = func.__name__
        self.tool_registry[tool_name] = {"schema": schema, "module_path": module_path, "function": func, "loaded": False}

    def load_tool_by_name(self, tool_name: str) -> bool:
        """Load a specific tool from registry into active tools.

        Parameters:
            tool_name (str): Name of the tool to load

        Returns:
            bool: True if loaded successfully, False if not in registry
        """
        if tool_name not in self.tool_registry:
            return False

        entry = self.tool_registry[tool_name]
        if entry["loaded"]:
            return True  # Already loaded

        # Add to active tools
        self.tools.append(entry["schema"])
        self.function_map[tool_name] = entry["function"]
        entry["loaded"] = True
        return True

    def unload_tool(self, tool_name: str) -> bool:
        """Remove tool from active set (but keep in registry).

        Parameters:
            tool_name (str): Name of the tool to unload

        Returns:
            bool: True if unloaded successfully, False if not loaded
        """
        if tool_name not in self.function_map:
            return False

        # Remove from active tools
        self.tools = [t for t in self.tools if self._get_tool_name(t) != tool_name]
        del self.function_map[tool_name]

        if tool_name in self.tool_registry:
            self.tool_registry[tool_name]["loaded"] = False

        return True

    def get_registry_info(self, filter: str = "") -> List[Dict[str, Any]]:
        """Get info about available tools in registry.

        Parameters:
            filter (str): Optional filter string to search tool names

        Returns:
            List[Dict[str, Any]]: List of tool info dicts with name, loaded status, description
        """
        results = []
        for name, entry in self.tool_registry.items():
            if filter and filter.lower() not in name.lower():
                continue
            results.append(
                {"name": name, "loaded": entry["loaded"], "description": self._extract_description(entry["schema"])}
            )
        return results

    def _get_tool_name(self, schema: Dict[str, Any]) -> str:
        """Extract tool name from schema (handles different formats)."""
        if "name" in schema:
            return schema["name"]
        elif "function" in schema and "name" in schema["function"]:
            return schema["function"]["name"]
        return ""

    def _extract_description(self, schema: Dict[str, Any]) -> str:
        """Extract description from tool schema (handles different formats)."""
        if "description" in schema:
            return schema["description"]
        elif "function" in schema and "description" in schema["function"]:
            return schema["function"]["description"]
        return ""

    def _prepare_function_source_and_context(self, func: Callable) -> tuple[str, dict]:
        """Prepare the source code and execution context for a function."""
        if inspect.isbuiltin(func) or inspect.ismethoddescriptor(func):
            return (self._create_builtin_wrapper(func), {})
        try:
            source = inspect.getsource(func)
            source = self._clean_function_source(source)
            if hasattr(func, "__globals__"):
                context = self._build_function_context(func)
                source = self._process_decorators(func, source, context)
                source = self._capture_helper_functions(func, source, context)
            else:
                context = {}
            return (source, context)
        except (TypeError, OSError):
            return (self._create_dynamic_wrapper(func), {})

    def _create_module_context_and_function(self, func: Callable, source: str, context: dict) -> Callable:
        """Create a module context and return the function with context attached."""
        module_name = f"dynamic_module_{hash(source)}"
        file_path = f"dynamic_module_{hash(str(func))}"
        module = ModuleType(module_name)
        module.__file__ = file_path
        module.__dict__.update(context)
        module_context = ModuleContext(
            name=module_name, source=source, file_path=file_path, namespace=module, code_hash=self._get_code_hash(source)
        )
        exec(source, module.__dict__)
        new_func = module.__dict__[func.__name__]
        new_func.__module_context__ = module_context
        self.modules[file_path] = module_context
        return new_func

    def _add_tools_from_file(self, filepath: str) -> None:
        """Add all non-private functions from a Python file as tools.

        Use when you want to add all suitable functions from a Python file.
        Handles module loading, dependency preservation, and context management.

        Parameters:
            filepath (str): Path to the Python file containing tool functions

        Raises:
            FileNotFoundError: If the specified file doesn't exist
            ModuleLoadError: If there's an error loading the module or its dependencies
            SyntaxError: If the Python file contains syntax errors

        Side Effects:
            - Creates module context for the file
            - Adds all non-private functions as tools
            - Preserves module dependencies and imports
            - Updates module registry

        Example:
            ```python
            handler._add_tools_from_file("path/to/tools.py")
            ```

        Note:
            - Only adds top-level functions (not nested in classes/functions)
            - Skips functions whose names start with underscore
            - Maintains original module context for all functions
            - Preserves source code for serialization
        """
        if not os.path.exists(filepath):
            raise FileNotFoundError(f"File '{filepath}' not found.")
        abs_file_path = os.path.abspath(filepath)
        module_name = f"dynamic_module_{hashlib.md5(abs_file_path.encode(), usedforsecurity=False).hexdigest()}"
        try:
            with open(abs_file_path, "r", encoding="utf-8") as file:
                source = file.read()
            module = ModuleType(module_name)
            module.__file__ = abs_file_path
            tree = ast.parse(source)
            # Top-level definitions only. A nested def is not a module attribute; if it shares
            # its name with something the file imports, looking that name up in the module
            # would find (and tag) the imported function.
            # Plain def only: exec_requests calls tools without awaiting them, so an async def
            # would return an un-run coroutine.
            function_nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef)]
            sys.path.insert(0, os.path.dirname(abs_file_path))
            try:
                exec(source, module.__dict__)
            finally:
                sys.path.pop(0)
            module_context = ModuleContext(
                name=module_name,
                source=source,
                file_path=abs_file_path,
                namespace=module,
                code_hash=self._get_code_hash(source),
            )
            self.modules[abs_file_path] = module_context
            for node in function_nodes:
                if not node.name.startswith("_"):
                    func = module.__dict__.get(node.name)
                    if func and _defined_in(func, module.__dict__, node.name, source):
                        func.__module_context__ = module_context
                        self.add_tool(func)
        except Exception as e:
            raise ModuleLoadError(f"Error loading module from {filepath}: {str(e)}") from e

    def _add_tools_from_module(self, module: ModuleType) -> None:
        """Add all non-private functions from a Python module as tools.

        Use when you want to add functions from an imported module or
        dynamically created module object.

        Parameters:
            module (ModuleType): Module object containing the tool functions

        Raises:
            ModuleLoadError: If module lacks both __file__ and __source__ attributes
            ImportError: If module dependencies cannot be resolved
            Exception: For other module processing errors

        Side Effects:
            - Creates module context if needed
            - Adds all non-private functions as tools
            - Updates module registry
            - Preserves module state and dependencies

        Example:
            ```python
            import my_tools
            handler._add_tools_from_module(my_tools)
            ```

        Note:
            - Module must have either __file__ or __source__ attribute
            - Only processes top-level functions
            - Skips functions whose names start with underscore
            - Maintains complete module context
        """
        if hasattr(module, "__file__") and os.path.exists(module.__file__):
            self._add_tools_from_file(module.__file__)
        elif hasattr(module, "__source__"):
            source = module.__source__
            module_name = f"dynamic_module_{hashlib.md5(module.__name__.encode(), usedforsecurity=False).hexdigest()}"
            try:
                dynamic_module = ModuleType(module_name)
                dynamic_module.__file__ = f"dynamic_module_{hash(source)}"
                exec(source, dynamic_module.__dict__)
                module_context = ModuleContext(
                    name=module_name,
                    source=source,
                    file_path=dynamic_module.__file__,
                    namespace=dynamic_module,
                    code_hash=self._get_code_hash(source),
                )
                self.modules[dynamic_module.__file__] = module_context
                for name, func in inspect.getmembers(dynamic_module, inspect.isfunction):
                    if not name.startswith("_") and _defined_in(func, dynamic_module.__dict__, name, source):
                        func.__module_context__ = module_context
                        self.add_tool(func)
            except Exception as e:
                raise ModuleLoadError(f"Error loading module {module.__name__}: {str(e)}") from e
        else:
            raise ModuleLoadError(f"Module {module.__name__} has neither file path nor source. Cannot load.")

    def _add_imports_to_source(self, module_context) -> str:
        """Add necessary imports to module source code by extracting existing imports."""
        source = module_context.source
        imports_needed = []

        # Track import line numbers so we can remove them later
        import_line_numbers = set()

        try:
            tree = ast.parse(source)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    # Track line numbers of import statements
                    if hasattr(node, "lineno"):
                        import_line_numbers.add(node.lineno)
                    for alias in node.names:
                        if alias.asname:
                            imports_needed.append(f"import {alias.name} as {alias.asname}")
                        else:
                            imports_needed.append(f"import {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    # Track line numbers of from...import statements
                    if hasattr(node, "lineno"):
                        import_line_numbers.add(node.lineno)
                    module_name = node.module or ""
                    names = []
                    for alias in node.names:
                        if alias.asname:
                            names.append(f"{alias.name} as {alias.asname}")
                        else:
                            names.append(alias.name)
                    if names:
                        imports_needed.append(f"from {module_name} import {', '.join(names)}")
        except SyntaxError:
            import_patterns = ["^import\\s+[\\w\\.,\\s]+", "^from\\s+[\\w\\.]+\\s+import\\s+[\\w\\.,\\s\\*]+"]
            source_lines = source.split("\n")
            for line_num, line in enumerate(source_lines, 1):
                line_stripped = line.strip()
                for pattern in import_patterns:
                    if re.match(pattern, line_stripped):
                        imports_needed.append(line_stripped)
                        import_line_numbers.add(line_num)
                        break
        try:
            tree = ast.parse(source)
            annotation_names = set()

            class AnnotationVisitor(ast.NodeVisitor):
                """Visits function definition nodes to extract type annotation information.

                Processes function return type annotations and parameter type annotations,
                extracting referenced type names for further analysis.

                Args:
                    node: The AST FunctionDef node to visit and process for type annotations.
                """

                def visit_FunctionDef(self, node):
                    """Visit a function definition node and extract names from type annotations.

                    Processes both return type annotations and parameter type annotations,
                    adding discovered names to the annotation_names collection.

                    Args:
                        node: The FunctionDef AST node to visit and process for type annotations.
                    """
                    if node.returns:
                        self._extract_names_from_annotation(node.returns, annotation_names)
                    for arg in node.args.args:
                        if arg.annotation:
                            self._extract_names_from_annotation(arg.annotation, annotation_names)
                    self.generic_visit(node)

                def visit_AsyncFunctionDef(self, node):
                    """Visit an async function definition node and extract type annotation names.

                    Processes the function's return type annotation and all parameter type annotations,
                    extracting referenced names into the annotation_names collection.

                    Args:
                        node: The AsyncFunctionDef AST node to process.
                    """
                    if node.returns:
                        self._extract_names_from_annotation(node.returns, annotation_names)
                    for arg in node.args.args:
                        if arg.annotation:
                            self._extract_names_from_annotation(arg.annotation, annotation_names)
                    self.generic_visit(node)

                def _extract_names_from_annotation(self, annotation, names_set):
                    """Extract all names from a type annotation."""
                    if isinstance(annotation, ast.Name):
                        names_set.add(annotation.id)
                    elif isinstance(annotation, ast.Attribute):
                        if isinstance(annotation.value, ast.Name):
                            names_set.add(annotation.value.id)
                    elif isinstance(annotation, ast.Subscript):
                        self._extract_names_from_annotation(annotation.value, names_set)
                        if hasattr(annotation, "slice"):
                            if isinstance(annotation.slice, ast.Name):
                                names_set.add(annotation.slice.id)
                            elif hasattr(annotation.slice, "elts"):
                                for elt in annotation.slice.elts:
                                    self._extract_names_from_annotation(elt, names_set)
                            else:
                                self._extract_names_from_annotation(annotation.slice, names_set)

            visitor = AnnotationVisitor()
            visitor.visit(tree)
            if hasattr(module_context, "namespace") and hasattr(module_context.namespace, "__dict__"):
                namespace_dict = module_context.namespace.__dict__
                typing_imports = []
                for name in annotation_names:
                    if name in namespace_dict:
                        value = namespace_dict[name]
                        if hasattr(value, "__module__") and value.__module__ == "typing":
                            typing_imports.append(name)
                if typing_imports:
                    typing_import = f"from typing import {', '.join(sorted(typing_imports))}"
                    imports_needed.append(typing_import)
                all_names_used = set()

                class NameCollector(ast.NodeVisitor):
                    """Visits Name nodes in an AST and collects variable names that are loaded.

                    This method is part of an AST visitor pattern that identifies variable names
                    being read (loaded) from their context, adding them to the global all_names_used set.

                    Args:
                        node: The AST Name node being visited.
                    """

                    def visit_Name(self, node):
                        """Visits AST Name nodes and tracks loaded variable names.

                        When encountering a Name node with a Load context, adds the variable name
                        to the global all_names_used set for tracking purposes. Continues traversal
                        to child nodes.

                        Args:
                            node: The AST Name node being visited.
                        """
                        if isinstance(node.ctx, ast.Load):
                            all_names_used.add(node.id)
                        self.generic_visit(node)

                name_collector = NameCollector()
                name_collector.visit(tree)
                module_imports = {}
                for name in all_names_used:
                    if name in namespace_dict:
                        value = namespace_dict[name]
                        if hasattr(value, "__module__") and value.__module__:
                            module_name = value.__module__
                            if module_name in ["functools", "itertools", "collections", "operator", "re", "math", "datetime"]:
                                if module_name not in module_imports:
                                    module_imports[module_name] = []
                                module_imports[module_name].append(name)
                for module_name, names in module_imports.items():
                    if names:
                        module_import = f"from {module_name} import {', '.join(sorted(names))}"
                        imports_needed.append(module_import)
        except Exception:
            pass

        # Remove duplicate imports
        unique_imports = []
        seen = set()
        for imp in imports_needed:
            if imp not in seen:
                unique_imports.append(imp)
                seen.add(imp)

        # Remove existing import lines from source before adding them back
        if import_line_numbers:
            source_lines = source.split("\n")
            # Filter out lines that are imports (1-indexed line numbers)
            filtered_lines = [line for i, line in enumerate(source_lines, 1) if i not in import_line_numbers]
            # Remove leading empty lines
            while filtered_lines and not filtered_lines[0].strip():
                filtered_lines.pop(0)
            source = "\n".join(filtered_lines)

        # Add imports to the beginning
        if unique_imports:
            import_block = "\n".join(unique_imports) + "\n\n"
            source = import_block + source

        return source

    def to_dict(self, for_persistence: bool = True, json_safe_globals: bool = True) -> Dict[str, Any]:
        """Serialize the ToolHandler state to a dictionary.

        Converts the complete state of the ToolHandler into a dictionary format
        suitable for persistence or deepcopy operations.

        Parameters:
            for_persistence (bool): If True, performs full serialization including
                globals for disk storage. If False, skips globals serialization
                for in-memory deepcopy operations (avoids circular reference issues).
            json_safe_globals (bool): If True (disk save), list/dict globals that
                JSON can't write are dropped. Pass False for in-memory copies, which
                keep those containers so copied tools can still read them.

        Returns:
            Dict[str, Any]: Dictionary containing:
                - Tool schemas and metadata
                - Module contexts and source code
                - Function mappings and relationships
                - Current requests and results
                - Tool registry for lazy-loading

        Note:
            - Preserves complete module contexts
            - Captures function source code
            - Includes function source code for reconstruction
            - Maintains tool relationships and dependencies
            - Stores both absolute and relative paths for portability
            - Includes tool registry state
            - When for_persistence=False, skips globals to avoid circular references
        """
        module_details = {}
        function_paths = {}
        cwd = os.getcwd()

        for file_path, module_context in self.modules.items():
            enhanced_source = module_context.source
            # Calculate relative path from current working directory
            try:
                if os.path.isabs(file_path):
                    rel_path = os.path.relpath(file_path, cwd)
                else:
                    rel_path = file_path
            except (ValueError, TypeError):
                # Can't calculate relative path (e.g., different drives on Windows)
                rel_path = None

            module_details[file_path] = {
                "name": module_context.name,
                "source": enhanced_source,
                "file_path": module_context.file_path,  # Absolute path (original)
                "relative_path": rel_path,  # Relative path for portability
                "code_hash": self._get_code_hash(enhanced_source),
            }

            # Only serialize globals for disk persistence
            # For deepcopy, skip globals to avoid circular reference issues with tool functions
            if for_persistence:
                module_details[file_path]["globals"] = self._serialize_globals(
                    module_context.namespace.__dict__, json_safe=json_safe_globals
                )

        for name, func in self.function_map.items():
            module_context = getattr(func, "__module_context__", None)
            if module_context:
                function_paths[name] = module_context.file_path
            else:
                function_paths[name] = "dynamic"
        # Serialize dynamic functions
        dynamic_functions = {}
        for name, func in self.function_map.items():
            if function_paths.get(name) == "dynamic":
                dynamic_functions[name] = self._serialize_dynamic_function(func)

        # Serialize tool registry
        registry_data = {}

        # First, add all tools from the explicit tool_registry
        for tool_name, entry in self.tool_registry.items():
            try:
                # Check if this tool has a module context
                func = entry["function"]
                module_context = getattr(func, "__module_context__", None)

                # Determine if we need to serialize the function
                if module_context:
                    # Function has module context, will be restored from module
                    func_data = None
                else:
                    # Dynamic function, needs to be serialized
                    func_data = self._serialize_dynamic_function(func)

                registry_data[tool_name] = {
                    "schema": entry["schema"],
                    "module_path": entry["module_path"],
                    "loaded": entry["loaded"],
                    "function": func_data,
                }
            except Exception:
                # Silently skip tools that can't be serialized
                # They will be restored from modules if possible
                pass

        # Also capture all tools in function_map that aren't in the registry
        # This ensures tools added via add_tool() (not lazy) are preserved
        for tool_name, func in self.function_map.items():
            if tool_name not in registry_data:
                try:
                    # Find the schema for this tool
                    schema = None
                    for tool_schema in self.tools:
                        if "name" in tool_schema and tool_schema["name"] == tool_name:
                            schema = tool_schema
                            break
                        elif "function" in tool_schema and "name" in tool_schema["function"]:
                            if tool_schema["function"]["name"] == tool_name:
                                schema = tool_schema
                                break

                    if schema:
                        module_context = getattr(func, "__module_context__", None)

                        # Determine module path and function data
                        if module_context:
                            module_path = module_context.file_path
                            func_data = None
                        else:
                            module_path = None
                            func_data = self._serialize_dynamic_function(func)

                        registry_data[tool_name] = {
                            "schema": schema,
                            "module_path": module_path,
                            "loaded": True,  # It's in function_map, so it was loaded
                            "function": func_data,
                        }
                except Exception:
                    # Silently skip tools that can't be serialized
                    pass

        result = {
            "class": f"{self.__class__.__module__}.{self.__class__.__name__}",
            "tools": self.tools.copy(),
            "requests": self.requests.copy(),
            "results": self.results.copy(),
            "modules": module_details,
            "function_paths": function_paths,
            "save_cwd": cwd,  # Store the working directory at save time
            "tool_registry": registry_data,  # Add registry data
        }

        # Add dynamic functions if any exist
        if dynamic_functions:
            result["dynamic_functions"] = dynamic_functions

        return result

    def _serialize_globals(self, namespace_dict: dict, json_safe: bool = True) -> dict:
        """Serialize globals including modules and other necessary objects.

        Parameters:
            json_safe (bool): True for disk saves: every value JSON can't write is stored
                with dill; if dill can't store it either, it is left out, or ValueError is
                raised when a function of the module reads it. False for in-memory copies
                (deepcopy), which never go through JSON: list/dict globals are kept as they
                are and other non-JSON values are skipped.
        """
        import base64
        import hashlib

        import dill

        serialized = {}
        referenced = None  # names local functions read; computed only if needed

        def pickle_or_refuse(k: str, v: Any) -> None:
            """Store a value JSON can't write with dill. This is the one rule for every such value.

            If dill can't store it either: raise if a function of this module reads the
            global (the loaded tool would fail or silently use a different value),
            otherwise leave it out.
            """
            nonlocal referenced
            try:
                pickled_value = dill.dumps(v)
            except Exception as e:
                if referenced is None:
                    referenced = _globals_read_by_local_functions(namespace_dict)
                if k in referenced:
                    raise ValueError(
                        f"Can't save global '{k}': a tool reads it, and neither JSON nor dill "
                        f"can store its value ({type(e).__name__}: {e}). Make it JSON- or "
                        "pickle-friendly, or build it inside the tool."
                    ) from e
                return
            serialized[k] = {
                "__pickled_value__": True,
                "pickled": base64.b64encode(pickled_value).decode("ascii"),
                "hash": hashlib.sha256(pickled_value).hexdigest(),
            }

        for k, v in namespace_dict.items():
            if k.startswith("__"):
                continue
            if isinstance(v, (int, float, str, bool)):
                serialized[k] = v
            elif isinstance(v, (list, dict)):
                # Containers can hold objects JSON can't write (e.g. LOOKUPS = [{1, 2}], or a
                # module-level pytestmark list). In-memory copies keep them as they are. Disk
                # saves store them with dill instead; only if dill can't either is the value
                # dropped, and then only when no tool in this module reads it.
                if json_safe:
                    try:
                        json.dumps(v)
                    except (TypeError, ValueError):
                        pickle_or_refuse(k, v)
                        continue
                serialized[k] = v
            elif isinstance(v, types.ModuleType):
                serialized[k] = {
                    "__module_type__": True,
                    "name": v.__name__,
                    "spec": getattr(v, "__spec__", None) and v.__spec__.name,
                }
            elif hasattr(v, "__module__") and hasattr(v, "__name__"):
                if k == "_original_func":
                    # Special handling for _original_func - use pickle with hash verification
                    try:
                        pickled_func = dill.dumps(v)
                        encoded_func = base64.b64encode(pickled_func).decode("ascii")
                        content_hash = hashlib.sha256(pickled_func).hexdigest()
                        serialized[k] = {
                            "__original_func__": True,
                            "pickled": encoded_func,
                            "name": v.__name__,
                            "hash": content_hash,
                            "provenance": {
                                "module": getattr(v, "__module__", None),
                                "qualname": getattr(v, "__qualname__", None),
                            },
                        }
                    except Exception as e:
                        print(f"Warning: Could not dill serialize _original_func: {e}")
                        pass  # Skip if we can't pickle
                elif k.startswith("_") and callable(v):
                    # Skip helper functions from dynamic modules - they'll be recreated from source
                    if (
                        hasattr(v, "__module__")
                        and v.__module__
                        and ("dynamic_module_" in v.__module__ or "__runtime__" in v.__module__)
                    ):
                        pass  # Skip dynamic module helper functions
                    else:
                        # Serialize helper functions using dill for non-dynamic modules
                        try:
                            pickled_func = dill.dumps(v)
                            encoded_func = base64.b64encode(pickled_func).decode("ascii")
                            content_hash = hashlib.sha256(pickled_func).hexdigest()
                            serialized[k] = {
                                "__helper_func__": True,
                                "pickled": encoded_func,
                                "name": v.__name__,
                                "hash": content_hash,
                                "provenance": {
                                    "module": getattr(v, "__module__", None),
                                    "qualname": getattr(v, "__qualname__", None),
                                },
                            }
                        except Exception as e:
                            print(f"Warning: Could not dill serialize helper function {k}: {e}")
                            pass  # Skip if we can't pickle
                elif callable(v) and not k.startswith("_"):
                    # Serialize imported callables (decorators, imported functions)
                    # These are necessary dependencies that need to be available during deserialization
                    try:
                        pickled_func = dill.dumps(v)
                        encoded_func = base64.b64encode(pickled_func).decode("ascii")
                        content_hash = hashlib.sha256(pickled_func).hexdigest()
                        serialized[k] = {
                            "__imported_callable__": True,
                            "pickled": encoded_func,
                            "name": v.__name__,
                            "hash": content_hash,
                            "provenance": {
                                "module": getattr(v, "__module__", None),
                                "qualname": getattr(v, "__qualname__", None),
                            },
                        }
                    except Exception as e:
                        print(f"Warning: Could not dill serialize imported callable {k}: {e}")
                        pass  # Skip if we can't pickle
                elif json_safe:
                    # A non-callable object that has __module__ and __name__
                    pickle_or_refuse(k, v)
            elif json_safe:
                # Every other value: None, tuples, sets, bytes, class instances, ...
                # (In-memory copies skip these, as before.)
                pickle_or_refuse(k, v)
        return serialized

    def _serialize_dynamic_function(self, func: Callable) -> Dict[str, Any]:
        """Serialize dynamic function using dill with metadata fallback"""
        import base64
        import hashlib

        # Try dill first
        try:
            import dill

            # Serialize the function
            serialized_data = dill.dumps(func)
            encoded_data = base64.b64encode(serialized_data).decode("ascii")

            # Create hash for verification
            content_hash = hashlib.sha256(serialized_data).hexdigest()

            return {
                "type": "dill",
                "success": True,
                "data": encoded_data,
                "hash": content_hash,
                "name": getattr(func, "__name__", "unknown"),
                "signature": str(inspect.signature(func)) if hasattr(func, "__code__") else "unknown",
            }
        except ImportError:
            pass  # Fall through to metadata-only
        except Exception as e:
            print(f"Warning: Dill serialization failed for {getattr(func, '__name__', 'unknown')}: {e}")

        # Fallback to metadata-only approach
        return self._serialize_function_metadata(func)

    def _serialize_function_metadata(self, func: Callable) -> Dict[str, Any]:
        """Serialize function metadata only (safe fallback)"""
        import hashlib
        import json

        try:
            metadata = {
                "name": getattr(func, "__name__", "unknown"),
                "doc": getattr(func, "__doc__", None),
                "module": getattr(func, "__module__", None),
                "qualname": getattr(func, "__qualname__", None),
            }

            # Try to get signature
            try:
                metadata["signature"] = str(inspect.signature(func))
            except (ValueError, TypeError):
                metadata["signature"] = "unknown"

            # Try to capture closure variable info (names and types only, not values)
            if hasattr(func, "__closure__") and func.__closure__:
                closure_info = []
                code = func.__code__
                for i, cell in enumerate(func.__closure__):
                    var_name = code.co_freevars[i]
                    try:
                        value = cell.cell_contents
                        closure_info.append(
                            {
                                "name": var_name,
                                "type": type(value).__name__,
                                "repr": (
                                    repr(value) if isinstance(value, (int, float, str, bool)) else f"<{type(value).__name__}>"
                                ),
                            }
                        )
                    except ValueError:
                        closure_info.append({"name": var_name, "type": "empty_cell"})
                metadata["closure_info"] = closure_info

            # Create hash of metadata
            json_str = json.dumps(metadata, sort_keys=True)
            content_hash = hashlib.sha256(json_str.encode()).hexdigest()

            return {
                "type": "metadata",
                "success": True,
                "metadata": metadata,
                "hash": content_hash,
                "name": metadata["name"],
                "signature": metadata["signature"],
            }

        except Exception as e:
            return {"type": "metadata", "success": False, "error": str(e), "error_type": type(e).__name__}

    def _deserialize_dynamic_function(self, func_data: Dict[str, Any]) -> Tuple[bool, Any]:
        """Restore function from serialized data"""
        if func_data.get("type") == "dill":
            return self._deserialize_with_dill(func_data)
        elif func_data.get("type") == "metadata":
            return self._deserialize_with_metadata(func_data)
        else:
            return False, f"Unknown serialization type: {func_data.get('type', 'unknown')}"

    def _deserialize_with_dill(self, func_data: Dict[str, Any]) -> Tuple[bool, Any]:
        """Deserialize function using dill"""
        import base64

        try:
            import dill

            if not func_data.get("success", False):
                return False, f"Original serialization failed: {func_data.get('error', 'unknown')}"

            # Decode and verify hash
            encoded_data = func_data["data"]
            serialized_data = base64.b64decode(encoded_data.encode("ascii"))

            computed_hash = hashlib.sha256(serialized_data).hexdigest()
            if computed_hash != func_data["hash"]:
                return False, "Hash mismatch - potential tampering detected"

            # Safe to deserialize after hash verification
            restored_func = dill.loads(serialized_data)
            return True, restored_func

        except ImportError:
            return False, "dill package not available for deserialization"
        except Exception as e:
            return False, f"Deserialization error: {type(e).__name__}: {str(e)}"

    def _deserialize_with_metadata(self, func_data: Dict[str, Any]) -> Tuple[bool, Any]:
        """Create informative placeholder from metadata"""
        try:
            if not func_data.get("success", False):
                return False, f"Original serialization failed: {func_data.get('error', 'unknown')}"

            metadata = func_data["metadata"]

            # Create a placeholder function that provides useful information
            def placeholder_func(*args, **kwargs):
                """Placeholder function that displays information about a dynamic function that cannot be restored.

                This function serves as a replacement for dynamic functions that lose their original
                implementation after serialization/deserialization. It provides diagnostic information
                about the original function including its name, signature, documentation, and closure
                details.

                Returns:
                    str: Formatted information string containing the original function's metadata
                        including name, signature, documentation, and closure information if available.
                """
                info = f"Dynamic function '{metadata['name']}' cannot be restored after save/load\n"
                info += f"Original signature: {metadata.get('signature', 'unknown')}\n"
                if metadata.get("doc"):
                    info += f"Documentation: {metadata['doc']}\n"
                if metadata.get("closure_info"):
                    info += f"Had closure variables: {[c['name'] for c in metadata['closure_info']]}\n"
                info += "Consider using file-based tools instead of dynamic functions for save/load compatibility."
                raise NotImplementedError(info)

            # Set metadata on placeholder
            placeholder_func.__name__ = metadata["name"]
            placeholder_func.__doc__ = f"Placeholder for dynamic function. Original doc: {metadata.get('doc', 'None')}"

            return True, placeholder_func

        except Exception as e:
            return False, f"Placeholder creation error: {type(e).__name__}: {str(e)}"

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ToolHandler":
        """Reconstruct a ToolHandler instance from serialized state.

        Use when restoring a previously serialized tool handler,
        such as when loading a saved bot state.

        Parameters:
            data (Dict[str, Any]): Serialized state from to_dict()

        Returns:
            ToolHandler: Reconstructed handler instance

        Side Effects:
            - Creates new module contexts
            - Reconstructs function objects
            - Restores tool registry
            - Preserves request/result history

        Note:
            - Only restores explicitly registered tools
            - Verifies code hashes for security
            - Maintains original module structure
            - Preserves execution state (requests/results)
            - Attempts to resolve module paths using multiple strategies
            - Restores tool registry for lazy-loading

        Example:
            ```python
            saved_state = handler.to_dict()
            # Later...
            new_handler = ToolHandler.from_dict(saved_state)
            ```
        """

        handler = cls()
        handler.results = data.get("results", [])
        handler.requests = data.get("requests", [])
        handler.tools = data.get("tools", []).copy()
        function_paths = data.get("function_paths", {})
        save_cwd = data.get("save_cwd", None)  # Directory where bot was saved

        # Track path remapping for function_paths
        path_remap = {}

        # Store all module functions for registry restoration
        all_module_functions = {}

        # Track failed modules for better error reporting
        failed_modules = []

        for file_path, module_data in data.get("modules", {}).items():
            current_code_hash = cls._get_code_hash(module_data["source"])
            if current_code_hash != module_data["code_hash"]:
                print(f"Warning: Code hash mismatch for module {file_path}. Skipping.")
                continue
            try:
                # Try to resolve the actual file path using multiple strategies
                resolved_path = cls._resolve_module_path(
                    original_path=module_data["file_path"], relative_path=module_data.get("relative_path"), save_cwd=save_cwd
                )

                if resolved_path != module_data["file_path"]:
                    # Path was remapped
                    path_remap[module_data["file_path"]] = resolved_path
                    print("Info: Remapped module path:")
                    print(f"  From: {module_data['file_path']}")
                    print(f"  To:   {resolved_path}")

                module = ModuleType(module_data["name"])
                module.__file__ = resolved_path
                source = module_data["source"]
                if "globals" in module_data:
                    cls._deserialize_globals(module.__dict__, module_data["globals"])

                # Add the directory containing the module to sys.path temporarily
                # This ensures imports within the module can be resolved
                module_dir = os.path.dirname(resolved_path) if os.path.isabs(resolved_path) else None
                if module_dir and module_dir not in sys.path:
                    sys.path.insert(0, module_dir)
                    try:
                        exec(source, module.__dict__)
                    finally:
                        sys.path.remove(module_dir)
                else:
                    exec(source, module.__dict__)

                module_context = ModuleContext(
                    name=module_data["name"],
                    source=source,
                    file_path=resolved_path,  # Use resolved path
                    namespace=module,
                    code_hash=current_code_hash,
                )
                handler.modules[resolved_path] = module_context  # Use resolved path as key

                # Map functions using the resolved path
                for func_name, path in function_paths.items():
                    # Check if this function belongs to this module (using original or remapped path)
                    # The path in function_paths is the original path, so we need to check both
                    # the original path and whether it was remapped to the current resolved_path
                    original_path_matches = path == module_data["file_path"]
                    remapped_path_matches = path in path_remap and path_remap[path] == resolved_path

                    if (original_path_matches or remapped_path_matches) and func_name in module.__dict__:
                        func = module.__dict__[func_name]
                        if callable(func):
                            if _defined_in(func, module.__dict__, func_name, source):
                                func.__module_context__ = module_context
                            handler.function_map[func_name] = func

                # Store all callable functions from this module for registry restoration
                for name, obj in module.__dict__.items():
                    if callable(obj) and not name.startswith("_"):
                        try:
                            # Tag only what this module defined: imported callables are shared,
                            # process-wide objects (see _defined_in).
                            if _defined_in(obj, module.__dict__, name, source):
                                # Some objects (like typing._SpecialForm) don't allow it
                                obj.__module_context__ = module_context
                            all_module_functions[name] = obj
                        except (AttributeError, TypeError):
                            # Skip objects that don't allow attribute assignment
                            pass

            except Exception as e:
                # Enhanced error reporting with details about expected functions
                module_name = module_data.get("name", file_path)
                expected_functions = [fn for fn, fp in function_paths.items() if fp == module_data["file_path"]]

                print(f"ERROR: Failed to load module {module_name}")
                print(f"  Error type: {type(e).__name__}")
                print(f"  Error message: {str(e)}")
                print(f"  Module file_path: {module_data.get('file_path')}")
                if "resolved_path" in locals():
                    print(f"  Resolved path: {resolved_path}")
                if expected_functions:
                    print(f"  Expected functions from this module: {expected_functions}")

                # Track failed module for summary reporting
                failed_modules.append(
                    {
                        "name": module_name,
                        "error": str(e),
                        "error_type": type(e).__name__,
                        "expected_functions": expected_functions,
                        "file_path": module_data.get("file_path"),
                    }
                )

                continue

        # Restore dynamic functions
        if "dynamic_functions" in data:
            for func_name, func_data in data["dynamic_functions"].items():
                success, result = handler._deserialize_dynamic_function(func_data)
                if success:
                    handler.function_map[func_name] = result
                    all_module_functions[func_name] = result
                else:
                    # Silently skip - dynamic functions often can't be restored
                    pass

        # Restore tool registry
        if "tool_registry" in data:
            for tool_name, entry_data in data["tool_registry"].items():
                try:
                    # Try to find the function
                    func = None

                    # First check if it's in function_map (loaded tools)
                    if tool_name in handler.function_map:
                        func = handler.function_map[tool_name]
                    # Then check all module functions (registered but not loaded)
                    elif tool_name in all_module_functions:
                        func = all_module_functions[tool_name]
                    # Finally try to deserialize if it's a dynamic function
                    elif entry_data.get("function"):
                        success, result = handler._deserialize_dynamic_function(entry_data["function"])
                        if success:
                            func = result

                    if func:
                        was_loaded = entry_data.get("loaded", False)
                        handler.tool_registry[tool_name] = {
                            "schema": entry_data["schema"],
                            "module_path": entry_data.get("module_path"),
                            "function": func,
                            "loaded": was_loaded,
                        }

                        # If the tool was loaded when saved, add it back to function_map
                        if was_loaded and tool_name not in handler.function_map:
                            handler.function_map[tool_name] = func

                except Exception:
                    # Silently skip tools that can't be restored
                    pass

        # Final validation: Check if expected functions were loaded
        expected_functions = set(function_paths.keys())
        loaded_functions = set(handler.function_map.keys())
        missing_functions = expected_functions - loaded_functions

        if missing_functions:
            print(f"\n{'='*70}")
            print(f"WARNING: {len(missing_functions)} function(s) failed to load during deserialization")
            print(f"{'='*70}")
            for func_name in sorted(missing_functions):
                expected_path = function_paths.get(func_name, "unknown")
                print(f"  - {func_name} (expected from: {expected_path})")

            if failed_modules:
                print(f"\nFailed modules ({len(failed_modules)}):")
                for failed in failed_modules:
                    print(f"  - {failed['name']}")
                    print(f"    Error: {failed['error_type']}: {failed['error']}")
                    if failed["expected_functions"]:
                        print(f"    Expected functions: {', '.join(failed['expected_functions'])}")

            print(f"\nSuccessfully loaded functions: {sorted(loaded_functions)}")
            print(f"{'='*70}\n")

        return handler

    @staticmethod
    def _resolve_module_path(original_path: str, relative_path: Optional[str], save_cwd: Optional[str]) -> str:
        """Resolve module path using multiple strategies.

        Tries to find the module file in this order:
        1. Original absolute path (if it exists)
        2. Relative path from current working directory
        3. Relative path from save working directory
        4. Basename in current working directory
        5. Falls back to original path (will use serialized source)

        Parameters:
            original_path: The original absolute path from when the bot was saved
            relative_path: The relative path from the save directory
            save_cwd: The working directory when the bot was saved

        Returns:
            str: The resolved path (may be the original if no better option found)
        """
        # Strategy 1: Try original path
        if os.path.exists(original_path):
            return original_path

        # Strategy 2: Try relative path from current directory
        if relative_path:
            cwd_relative = os.path.join(os.getcwd(), relative_path)
            if os.path.exists(cwd_relative):
                return os.path.abspath(cwd_relative)

        # Strategy 3: Try relative path from save directory
        if relative_path and save_cwd:
            save_relative = os.path.join(save_cwd, relative_path)
            if os.path.exists(save_relative):
                return os.path.abspath(save_relative)

        # Strategy 4: Try just the basename in current directory
        basename = os.path.basename(original_path)
        cwd_basename = os.path.join(os.getcwd(), basename)
        if os.path.exists(cwd_basename):
            return os.path.abspath(cwd_basename)

        # Strategy 5: Check if there's a file with the same name in common locations
        # Look for tools/ subdirectory
        tools_path = os.path.join(os.getcwd(), "tools", basename)
        if os.path.exists(tools_path):
            return os.path.abspath(tools_path)

        # Fallback: Return original path
        # The module will still work using the serialized source code
        return original_path

    @staticmethod
    def _deserialize_globals(module_dict: dict, serialized_globals: dict):
        """Deserialize globals including module reconstruction with hash verification."""
        import base64
        import hashlib
        import importlib

        import dill

        for k, v in serialized_globals.items():
            if isinstance(v, dict) and v.get("__module_type__"):
                module_name = v["name"]
                try:
                    imported_module = importlib.import_module(module_name)
                    module_dict[k] = imported_module
                except ImportError as e:
                    print(f"Warning: Could not import module {module_name}: {e}")
            elif isinstance(v, dict) and v.get("__original_func__"):
                # Reconstruct _original_func from pickled data with hash verification
                try:
                    encoded_func = v["pickled"]
                    pickled_func = base64.b64decode(encoded_func.encode("ascii"))

                    # Verify hash if present
                    if "hash" in v:
                        computed_hash = hashlib.sha256(pickled_func).hexdigest()
                        if computed_hash != v["hash"]:
                            func_name = v.get("name", "unknown")
                            print(f"Warning: Hash mismatch for _original_func {func_name} - skipping deserialization")
                            continue

                    module_dict[k] = dill.loads(pickled_func)
                except Exception:
                    # Silently skip - source code execution will handle this
                    pass
            elif isinstance(v, dict) and v.get("__helper_func__"):
                # Reconstruct helper function from pickled data with hash verification
                try:
                    encoded_func = v["pickled"]
                    pickled_func = base64.b64decode(encoded_func.encode("ascii"))

                    # Verify hash if present
                    if "hash" in v:
                        computed_hash = hashlib.sha256(pickled_func).hexdigest()
                        if computed_hash != v["hash"]:
                            func_name = v.get("name", "unknown")
                            print(f"Warning: Hash mismatch for helper function {func_name} - skipping deserialization")
                            continue

                    module_dict[k] = dill.loads(pickled_func)
                except Exception:
                    # Silently skip - source code execution will handle this
                    pass
            elif isinstance(v, dict) and v.get("__pickled_value__"):
                # A global that JSON couldn't write, stored with dill (see _serialize_globals).
                try:
                    pickled_value = base64.b64decode(v["pickled"].encode("ascii"))
                    if "hash" in v and hashlib.sha256(pickled_value).hexdigest() != v["hash"]:
                        print(f"Warning: Hash mismatch for global {k} - skipping deserialization")
                        continue
                    module_dict[k] = dill.loads(pickled_value)
                except Exception as e:
                    print(f"Warning: Could not restore global {k}: {e}")
            elif isinstance(v, dict) and v.get("__imported_callable__"):
                # Reconstruct imported callable (decorator, imported function)
                # from pickled data with hash verification
                try:
                    encoded_func = v["pickled"]
                    pickled_func = base64.b64decode(encoded_func.encode("ascii"))

                    # Verify hash if present
                    if "hash" in v:
                        computed_hash = hashlib.sha256(pickled_func).hexdigest()
                        if computed_hash != v["hash"]:
                            func_name = v.get("name", "unknown")
                            print(f"Warning: Hash mismatch for imported callable {func_name} - skipping deserialization")
                            continue

                    module_dict[k] = dill.loads(pickled_func)
                except Exception:
                    # Silently skip - these are from dynamic modules and will be
                    # recreated by source code execution
                    pass
            else:
                module_dict[k] = v

    def get_tools_json(self) -> str:
        """Get a JSON string representation of all registered tools.

        Use when you need a serialized view of the available tools,
        such as for debugging or external tool discovery.

        Returns:
            str: JSON string containing all tool schemas, formatted with indentation

        Example:
            ```python
            tools_json = handler.get_tools_json()
            print(f"Available tools: {tools_json}")
            ```
        """
        return json.dumps(self.tools, indent=1)

    def clear(self) -> None:
        """Clear all stored tool results and requests.

        Use when you need to reset the handler's execution state
        without affecting the registered tools.

        Side Effects:
            - Empties self.results list
            - Empties self.requests list
        """
        self.results = []
        self.requests = []
        self._recorded = {}
        self._last_execution = None

    def add_request(self, request: Dict[str, Any]) -> None:
        """Add a new tool request to the pending requests.

        Use when manually adding a tool request rather than
        extracting it from an LLM response.

        Parameters:
            request (Dict[str, Any]): Tool request schema to add

        Side Effects:
            - Appends request to self.requests list
        """
        self.requests.append(request)

    def add_result(self, result: Dict[str, Any]) -> None:
        """Add a new tool result to the stored results.

        Use when manually adding a tool result rather than
        generating it through exec_requests().

        Parameters:
            result (Dict[str, Any]): Tool result schema to add

        Side Effects:
            - Appends result to self.results list
        """
        self.results.append(result)

    def get_results(self) -> List[Dict[str, Any]]:
        """Get all stored tool execution results.

        Use when you need to access the complete history of
        tool execution results.

        Returns:
            List[Dict[str, Any]]: List of all tool result schemas
        """
        return self.results

    def get_requests(self) -> List[Dict[str, Any]]:
        """Get all stored tool requests.

        Use when you need to access the complete history of
        tool execution requests.

        Returns:
            List[Dict[str, Any]]: List of all tool request schemas
        """
        return self.requests

    @staticmethod
    def _get_code_hash(code: str) -> str:
        """Generate an MD5 hash of a code string.

        Use when creating a unique identifier for code content
        or verifying code integrity during deserialization.

        Parameters:
            code (str): Source code string to hash

        Returns:
            str: MD5 hash of the code string
        """
        return hashlib.md5(code.encode(), usedforsecurity=False).hexdigest()

    def __str__(self) -> str:
        """Create a simple string representation of the ToolHandler.

        Use when you need a quick overview of the handler's state,
        showing just the number of tools and modules.

        Returns:
            str: Brief summary string showing tool and module counts

        Example:
            ```python
            handler = ToolHandler()
            print(handler)  # "ToolHandler with 5 tools and 2 modules"
            ```
        """
        return f"ToolHandler with {len(self.tools)} tools and {len(self.modules)} modules"

    def __repr__(self) -> str:
        """Create a detailed string representation of the ToolHandler.

        Use when you need a complete technical view of the handler's state,
        including all tool names and module paths.

        Returns:
            str: Detailed string showing:
                - List of all registered tool names
                - List of all module paths

        Example:
            ```python
            handler = ToolHandler()
            print(repr(handler))  # Shows all tools and modules
            ```
        """
        tool_names = list(self.function_map.keys())
        return f"ToolHandler(tools={tool_names}, modules={list(self.modules.keys())})"


class Mailbox(ABC):
    """Abstract base class for LLM service communication.

    Mailbox provides a standardized interface for sending messages to and receiving
    responses from different LLM services (OpenAI, Anthropic, etc.). It handles:
    - Message formatting and sending
    - Response parsing and processing
    - Logging of all communications
    - Tool result integration

    The class abstracts away the differences between various LLM APIs,
    providing a consistent interface for the Bot class.

    Example:
        ```python
        class AnthropicMailbox(Mailbox):
            def send_message(self, bot):
                # Implementation for Anthropic API
                pass

            def process_response(self, response, bot=None):
                # Parse Anthropic response format
                pass
        ```
    """

    def __init__(self):
        self.log_file = "data\\mailbox_log.txt"

    def log_message(self, message: str, direction: str) -> None:
        """Logs a message with timestamp and direction to the log file.

        Args:
            message (str): The message content to be logged.
            direction (str): The direction indicator (e.g., 'sent', 'received') that will be uppercased in the log entry.
        """
        timestamp = formatted_datetime()
        log_entry = f"[{timestamp}] {direction.upper()}:\n{message}\n\n"
        with open(self.log_file, "a", encoding="utf-8") as file:
            file.write(log_entry)

    @abstractmethod
    def send_message(self, bot: "Bot") -> Dict[str, Any]:
        """Send a message to the LLM service.

        Use to handle the specifics of communicating with a particular LLM API.
        Must handle message formatting, API calls, and initial response parsing.

        Parameters:
            bot (Bot): Reference to the bot instance making the request.
                      Contains conversation history and configuration.

        Returns:
            Dict[str, Any]: Raw response from the LLM service

        Raises:
            Exception: For API errors, rate limits, or other communication issues

        Note:
            - Should use bot.conversation for message history
            - May handle tool results depending on API requirements
            - Should respect bot.model_engine and other configuration
        """
        raise NotImplementedError("You must implement this method in a subclass")

    @abstractmethod
    def process_response(self, response: Dict[str, Any], bot: Optional["Bot"] = None) -> Tuple[str, str, Dict[str, Any]]:
        """Process the raw LLM response into a standardized format.

        Use to convert service-specific response formats into a consistent structure
        that can be used by the Bot class. Handles extraction of message content,
        role information, and any additional metadata.

        Parameters:
            response (Dict[str, Any]): Raw response from the LLM service
            bot (Optional[Bot]): Reference to bot instance, required for services
                that need to send additional messages during processing (e.g.,
                OpenAI's tool handling)

        Returns:
            Tuple[str, str, Dict[str, Any]]: Processed response containing:
                - response_text: The main message content
                - role: Message sender's role (e.g., "assistant")
                - metadata: Additional information to be stored with the message

        Note:
            - If tool_handler is present, tool requests and results are already
              processed and available in tool_handler.requests/results
            - Metadata dict is passed directly to ConversationNode's kwargs
            - Each metadata item becomes an attribute of the ConversationNode
        """
        raise NotImplementedError("You must implement this method in a subclass")

    def _log_outgoing(self, conversation: ConversationNode, model: Engines, max_tokens, temperature):
        log_message = {
            "date": formatted_datetime(),
            "messages": conversation._build_messages(),
            "max_tokens": max_tokens,
            "temperature": temperature,
            "model": model,
        }
        self._log_message(json.dumps(log_message, indent=1), "OUTGOING")

    def _log_incoming(self, processed_response):
        log_message = {"date": formatted_datetime(), "response": processed_response}
        self._log_message(json.dumps(log_message, indent=1), "INCOMING")

    def _log_message(self, message: str, direction: str) -> None:
        timestamp = formatted_datetime()
        log_entry = f"[{timestamp}] {direction.upper()}:\n{message}\n\n"
        with open(self.log_file, "a", encoding="utf-8") as file:
            file.write(log_entry)


class Bot(ABC):
    """Abstract base class for LLM-powered conversational agents.

    The Bot class provides a unified interface for working with different LLM services,
    handling conversation management, tool usage, and state persistence. Key features:

    - Simple primary interface (respond(), chat())
    - Comprehensive tool support
    - Complete state preservation
    - Tree-based conversation management
    - Configurable parameters for each LLM

    The class is designed to make basic usage simple while allowing access to
    advanced features when needed.

    Attributes:
        api_key (Optional[str]): API key for the LLM service
        name (str): Name identifier for the bot
        model_engine (Engines): The specific LLM model to use
        max_tokens (int): Maximum tokens in model responses
        temperature (float): Randomness in model responses (0.0-1.0)
        role (str): Bot's role identifier
        role_description (str): Detailed description of bot's role
        conversation (ConversationNode): Current conversation state
        system_message (str): System-level instructions for the bot
        tool_handler (Optional[ToolHandler]): Manager for bot's tools
        mailbox (Optional[Mailbox]): Handler for LLM communication
        autosave (bool): Whether to automatically save state

    Example:
        ```python
        class MyBot(Bot):
            def __init__(self, api_key: str):
                super().__init__(
                    api_key=api_key,
                    model_engine=Engines.GPT4,
                    name="MyBot",
                    role="assistant",
                    role_description="A helpful AI assistant"
         )

        bot = MyBot("api_key")
        bot.add_tools(my_tools)
        response = bot.respond("Hello!")
        ```
    """

    def __init__(
        self,
        api_key: Optional[str],
        model_engine: Model,
        max_tokens: int,
        temperature: float,
        name: str,
        role: str,
        role_description: str,
        conversation: Optional[ConversationNode] = None,
        tool_handler: Optional[ToolHandler] = None,
        mailbox: Optional[Mailbox] = None,
        autosave: bool = True,
        enable_tracing: Optional[bool] = None,
        callbacks: Optional["BotCallbacks"] = None,
    ) -> None:
        """Initialize a new Bot instance.

        Parameters:
            api_key (Optional[str]): API key for the LLM service
            model_engine (Model): The model to use. CLAUDE_*_LATEST shortcuts are resolved
                to a concrete model via the API; retired models raise ModelResolutionError.
            max_tokens (int): Maximum tokens in model responses
            temperature (float): Randomness in model responses (0.0-1.0)
            name (str): Name identifier for the bot
            role (str): Bot's role identifier
            role_description (str): Detailed description of bot's role
            conversation (Optional[ConversationNode]): Initial conversation state
            tool_handler (Optional[ToolHandler]): Manager for bot's tools
            mailbox (Optional[Mailbox]): Handler for LLM communication
            autosave (bool): Whether to automatically save state after responses. Saves to cwd.
            enable_tracing (Optional[bool]): Enable OpenTelemetry tracing. None uses the default:
                True, or False if the environment has BOTS_ENABLE_TRACING=false.
            callbacks (Optional[BotCallbacks]): Callback system for progress/monitoring. None disables callbacks.
        """
        self.api_key = api_key
        self.name = name
        self.model_engine = model_engine
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.role = role
        self.role_description = role_description
        # A fresh root per bot: a shared default node would leak replies between bots
        self.conversation: ConversationNode = conversation if conversation is not None else ConversationNode._create_empty()
        self.system_message = ""
        self.tool_handler = tool_handler
        self.mailbox = mailbox
        self.autosave = autosave
        self.filename = None  # Track source filename for intelligent save behavior
        self.callbacks = callbacks  # Optional callback system for progress/monitoring
        # Per-bot metrics are opt-in: set bot_id to a string and this bot's tokens, cost and
        # timings are also recorded under that id (see bots.observability.metrics.get_bot_cost).
        # Copies made from this bot keep the same id unless you change it.
        self.bot_id: Optional[str] = None

        # Determine if tracing should be enabled
        if enable_tracing is None:
            # Not specified: on, unless tracing is unavailable, the SDK is disabled
            # (OTEL_SDK_DISABLED=true), or BOTS_ENABLE_TRACING=false.
            self._tracing_enabled = TRACING_AVAILABLE and is_tracing_enabled() and get_default_tracing_preference()
        else:
            # User explicitly specified, respect their choice (but still check if SDK is disabled)
            self._tracing_enabled = TRACING_AVAILABLE and enable_tracing and is_tracing_enabled()

        # Resolve to a concrete, current model: looks up strings, resolves
        # CLAUDE_*_LATEST shortcuts via the API, and rejects retired models.
        # Raises ModelResolutionError rather than falling back silently.
        self.model_engine = self._resolve_model_engine(model_engine, api_key)

    @staticmethod
    def _resolve_model_engine(model_engine: Any, api_key: Optional[str]) -> "Model":
        """Resolve the constructor's model argument. Subclasses (e.g. MockBot) may override."""
        return resolve_model(model_engine, api_key=api_key)

    def respond(self, prompt: str, role: str = "user") -> str:
        """Send a prompt to the bot and get its response.

        This is the primary interface for interacting with the bot. The method:
        1. Adds the prompt to the conversation history
        2. Sends the conversation to the LLM
        3. Processes any tool usage requests
        4. Returns the final response

        Parameters:
            prompt (str): The message to send to the bot
            role (str): Role of the message sender (defaults to 'user')

        Returns:
            str: The bot's response text

        Note:
            - Automatically saves state if autosave is enabled
            - Tool usage is handled automatically if tools are available
            - Full conversation context is maintained

        Example:
            ```python
            bot.add_tools(file_tools)
            response = bot.respond("Please read config.json")
            ```
        """
        start_time = time.time()
        success = False
        try:
            if self._tracing_enabled and tracer:
                with tracer.start_as_current_span("bot.respond") as span:
                    span.set_attribute("bot.name", self.name)
                    span.set_attribute("bot.model", self.model_engine.value)
                    span.set_attribute("prompt.length", len(prompt))
                    span.set_attribute("prompt.role", role)
                    reply = self._respond_impl(prompt, role)
            else:
                reply = self._respond_impl(prompt, role)
            success = True
            return reply
        finally:
            self._record_response_time(time.time() - start_time, success)

    def _record_response_time(self, duration: float, success: bool) -> None:
        """Record the bot.response_time metric for one respond() call."""
        if not (METRICS_AVAILABLE and metrics):
            return
        try:
            provider, model = _provider_and_model(self)
            metrics.record_response_time(duration, provider, model, success=success, bot_id=_metrics_bot_id(self))
        except Exception as e:
            logger.warning(f"Failed to record response time: {e}")

    def _call_api(self) -> Any:
        """Send the conversation through the mailbox, reporting the call to callbacks.

        on_api_call_start fires before the request and on_api_call_error if it raises.
        on_api_call_complete fires later, in _cvsn_respond, once the reply is on the
        conversation tree.
        """
        provider, model = _provider_and_model(self)
        metadata = {"bot_name": self.name, "provider": provider, "model": model}
        notify_callbacks(self, "on_api_call_start", metadata=dict(metadata))
        try:
            if METRICS_AVAILABLE and metrics:
                # What this call records goes into a dict of its own (per thread), so another
                # bot recording at the same moment cannot change this bot's numbers. owner=self:
                # if a tool in this call makes another bot respond, that bot's usage stays out.
                with metrics.capture_call_metrics(owner=self) as captured:
                    try:
                        return self.mailbox.send_message(self)
                    finally:
                        self._last_metrics = dict(captured)
            return self.mailbox.send_message(self)
        except Exception as e:
            notify_callbacks(self, "on_api_call_error", e, metadata=dict(metadata))
            raise

    @property
    def last_metrics(self) -> Dict[str, Any]:
        """Tokens, cost and duration of this bot's most recent API call.

        Keys: input_tokens, output_tokens, cached_tokens, cost, duration. The values belong
        to this bot only and reading does not clear them, unlike the process-wide slot behind
        bots.observability.metrics.get_and_clear_last_metrics(). All zero before the first
        call. The same dict is passed to on_api_call_complete as metadata["metrics"].
        """
        last = getattr(self, "_last_metrics", None)
        if last is None:
            return {"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0, "cost": 0.0, "duration": 0.0}
        return dict(last)

    def _respond_impl(self, prompt: str, role: str = "user") -> str:
        """Internal implementation of respond without tracing."""
        # Invoke on_respond_start callback
        if self.callbacks:
            try:
                self.callbacks.on_respond_start(prompt, metadata={"bot_name": self.name, "model": self.model_engine.value})
            except Exception as e:
                logger.warning(f"Callback on_respond_start failed: {e}")

        try:
            if role == "user":
                self._answer_open_tool_calls()
            self.conversation = self.conversation._add_reply(content=prompt, role=role)
            if self.autosave:
                self.save(f"{self.name}", quicksave=True)
            reply, _ = self._cvsn_respond()
            if self.autosave:
                self.save(f"{self.name}", quicksave=True)

            # Invoke on_respond_complete callback
            if self.callbacks:
                try:
                    self.callbacks.on_respond_complete(reply, metadata={"bot_name": self.name})
                except Exception as e:
                    logger.warning(f"Callback on_respond_complete failed: {e}")

            return reply
        except Exception as e:
            # Invoke on_respond_error callback
            if self.callbacks:
                try:
                    self.callbacks.on_respond_error(e, metadata={"bot_name": self.name, "prompt": prompt})
                except Exception as callback_error:
                    logger.warning(f"Callback on_respond_error failed: {callback_error}")
            raise

    def add_tools(self, *args, lazy: bool = False) -> None:
        """Add Python functions as tools available to the bot.

        Use to provide the bot with capabilities by adding Python functions
        as tools. Functions' docstrings are used to describe the tools to the LLM.

        The method is highly flexible in what it accepts:
        - Individual Python functions
        - Python files containing functions
        - Imported Python modules
        - Mixed combinations of the above
        - Lists/tuples of any supported type

        Parameters:
            *args: Variable arguments that can be:
                - str: Path to Python file with tools
                - ModuleType: Module containing tools
                - Callable: Single function to add
                - List/Tuple: Collection of any above types
            lazy (bool): If True, register tools without loading them into active set.
                        Tools can be loaded later with load_tools(). Default False.

        Raises:
            TypeError: If an argument is not a supported type
            FileNotFoundError: If a specified file doesn't exist
            ModuleLoadError: If there's an error loading a module

        Example:
            ```python
            # Single function
            bot.add_tools(calculate_area)

            # Multiple files and modules
            bot.add_tools(
                "tools/file_ops.py",
                math_tools,
                "tools/network.py",
                [process_data, custom_sort]
            )

            # Lazy loading - register without loading
            bot.add_tools("tools/optional.py", lazy=True)
            ```

        Note:
            - Only adds top-level functions (not nested or class methods)
            - Preserves full module context for imported tools
            - Tools persist across save/load cycles
            - Lazy-loaded tools can be loaded with load_tools()
        """

        def process_item(item):
            """Process a tool item by adding it to the tool handler based on its type.

            Handles different types of tool sources including file paths, modules, and callable objects.
            The method delegates to appropriate tool handler methods based on the item's type.

            Args:
                item: The tool item to process. Can be a string (file path), ModuleType (module),
                    or Callable (function/method).
            """
            if isinstance(item, str):
                if lazy:
                    # For lazy loading from files, we need to load and register each function
                    import importlib.util

                    spec = importlib.util.spec_from_file_location("temp_module", item)
                    if spec and spec.loader:
                        module = importlib.util.module_from_spec(spec)
                        spec.loader.exec_module(module)
                        for name in dir(module):
                            obj = getattr(module, name)
                            if callable(obj) and not name.startswith("_"):
                                self.tool_handler.register_tool(obj, module_path=item)
                else:
                    self.tool_handler._add_tools_from_file(item)
            elif isinstance(item, ModuleType):
                if lazy:
                    # Register all functions from module
                    for name in dir(item):
                        obj = getattr(item, name)
                        if callable(obj) and not name.startswith("_"):
                            self.tool_handler.register_tool(obj, module_path=item.__name__)
                else:
                    self.tool_handler._add_tools_from_module(item)
            elif isinstance(item, Callable):
                if lazy:
                    self.tool_handler.register_tool(item)
                else:
                    self.tool_handler.add_tool(item)
            elif isinstance(item, (list, tuple)):
                for subitem in item:
                    process_item(subitem)
            else:
                raise TypeError(f"Unsupported type for tool addition: {type(item)}")

        for arg in args:
            process_item(arg)

    def _cvsn_respond(self) -> Tuple[str, ConversationNode]:
        """Process a conversation turn with the LLM, including tool handling.

        Use when implementing core conversation flow. This method:
        1. Gets LLM response using current conversation context
        2. Handles any tool usage requests
        3. Updates conversation history
        4. Manages tool results and context

        Returns:
            Tuple[str, ConversationNode]:
                - response_text: The LLM's response text
                - node: The new conversation node created

        Raises:
            Exception: Any errors from LLM communication or tool execution

        Side Effects:
            - Updates conversation tree with new node
            - Processes tool requests if any
            - Updates tool results in conversation context

        Note:
            - Clears tool handler state before processing
            - Automatically handles tool request extraction
            - Maintains conversation tree structure
            - Preserves tool execution results
        """
        if self._tracing_enabled and tracer:
            with tracer.start_as_current_span("bot._cvsn_respond") as span:
                try:
                    self.tool_handler.clear()
                    response = self._call_api()
                    _ = self.tool_handler.extract_requests(response)
                    span.set_attribute("tool.request_count", len(self.tool_handler.requests))
                    with bot_step(self, "process_response"):
                        text, role, data = self.mailbox.process_response(response, self)
                    self._reply_and_run_tools(text, role, data)
                    span.set_attribute("tool.result_count", len(self.tool_handler.results))
                    return (text, self.conversation)
                except Exception as e:
                    span.record_exception(e)
                    raise e
        else:
            try:
                self.tool_handler.clear()
                response = self._call_api()
                _ = self.tool_handler.extract_requests(response)
                with bot_step(self, "process_response"):
                    text, role, data = self.mailbox.process_response(response, self)
                self._reply_and_run_tools(text, role, data)
                return (text, self.conversation)
            except Exception as e:
                raise e

    def _reply_and_run_tools(self, text: str, role: str, data: Dict[str, Any]) -> None:
        """Add the reply node with its tool calls, run the tools, and store their results.

        From the moment the calls are on the node, Ctrl+C at any point (in the callback,
        during the tools, or between the tools finishing and their results being stored)
        still leaves a result for every call: the next request is rejected otherwise. Then
        Ctrl+C reaches the caller.
        """
        self.conversation = self.conversation._add_reply(content=text, role=role, **data)
        calls_node = self.conversation
        handler = self.tool_handler
        requests = handler.requests
        try:
            calls_node._add_tool_calls(handler.requests)

            # Invoke callback to display bot response before tools execute
            if self.callbacks:
                try:
                    metadata = {"bot_response": text, "tool_count": len(handler.requests)}
                    metadata["metrics"] = self.last_metrics
                    self.callbacks.on_api_call_complete(metadata=metadata)
                except Exception as e:
                    logger.warning(f"Callback on_api_call_complete failed: {e}")

            if handler.requests:
                with bot_step(self, "execute_tools", tool_count=len(handler.requests)):
                    handler.exec_requests()
            else:
                handler.exec_requests()
            # A tool that made this bot respond has replaced the requests with its own;
            # conditions such as tool_not_used must see this turn's.
            handler.requests = requests
            self._leave_nested_replies(calls_node)
            # Inside the guard: Ctrl+C between the tools finishing and this line completing is
            # handled below. Results go to the cursor, which a tool may have moved on purpose
            # (remove_context can remove the calling node itself).
            self.conversation._add_tool_results(handler.results)
        except KeyboardInterrupt:
            self._store_interrupted_tool_results(calls_node)
            raise

    def _leave_nested_replies(self, calls_node: ConversationNode) -> None:
        """Return the cursor to calls_node if a tool made this bot respond.

        Whatever is below calls_node when its tools have just run was added by them. Such an
        exchange stays in the tree as a side branch, but the turn, and its tool results,
        belong to calls_node. A cursor that a tool moved anywhere else is left alone.
        """
        node: Optional[ConversationNode] = self.conversation
        while node is not None and node is not calls_node:
            node = node.parent
        if node is calls_node:
            self.conversation = calls_node

    def _answer_open_tool_calls(self) -> None:
        """Give the current node's unanswered tool calls a stand-in result before a new prompt.

        A tool that makes its own bot respond does so while its call is still open, and the
        providers reject a request with an unanswered call. The real result replaces the
        stand-in when the tool finishes.
        """
        node = self.conversation
        if node.role != "assistant" or not node.tool_calls:
            return
        held = node.tool_results + node.pending_results + [r for reply in node.replies for r in reply.tool_results]
        answered = {_result_id(result) for result in held}

        def call_id(call: Any) -> Optional[str]:
            # Gemini calls without an id carry a local one, which their results are stored under.
            return (call.get("id") or call.get("local_id")) if isinstance(call, dict) else None

        stand_ins = [
            self.tool_handler.generate_response_schema(call, "[This tool's result is not available yet]")
            for call in node.tool_calls
            if call_id(call) and call_id(call) not in answered
        ]
        if stand_ins:
            node._add_tool_results(stand_ins)

    def _store_interrupted_tool_results(self, calls_node: ConversationNode) -> None:
        """Answer every tool call on calls_node after Ctrl+C.

        If the tools ran (fully or partly), exec_requests published the finished results plus
        cancellations for the rest. If they never started (Ctrl+C in a callback), every call
        is cancelled without running. The results go to the node that holds the calls, even
        if a tool moved the cursor (e.g. branch_self) before the interrupt.
        """
        self.tool_handler.store_interrupted_results(calls_node)

    def set_system_message(self, message: str) -> None:
        """Set the system-level instructions for the bot.

        Use to provide high-level guidance or constraints that should
        apply to all of the bot's responses.

        Parameters:
            message (str): System instructions for the bot

        Example:
            ```python
            bot.set_system_message(
                "You are a code review expert. Focus on security and performance."
            )
            ```
        """
        self.system_message = message

    def _serialize_for_deepcopy(self) -> dict:
        """Serialize the bot's state for deepcopy operations (same-runtime).

        Uses dill to preserve complex objects like wrapped methods, closures,
        and other non-JSON-serializable state. This is optimized for same-runtime
        operations like branch_self where we want to preserve everything.

        Returns:
            dict: Serialized bot state with dill-preserved complex objects

        Note:
            - Uses dill for rich object preservation
            - Preserves wrapped methods (e.g., from make_bot_interruptible)
            - Preserves callbacks for branch operations
            - Not suitable for disk storage (use _serialize() for that)
            - Tool handler is preserved by reference (not serialized) to avoid issues
        """
        import base64

        try:
            import dill
        except ImportError:
            # Fallback to regular serialization if dill not available
            return self._serialize()

        # Start with all instance attributes
        data = {}

        for key, value in self.__dict__.items():
            if key.startswith("_"):
                # Skip private attributes except _tracing_enabled
                if key == "_tracing_enabled":
                    data["enable_tracing"] = value
                continue

            # Handle special cases
            if key == "api_key":
                # Don't serialize API key even for deepcopy
                continue
            elif key == "mailbox":
                # Mailbox needs special handling - it will be reconstructed
                continue
            elif key == "callbacks":
                # Preserve callbacks for deepcopy (they're needed in branches)
                data["_callbacks_preserved"] = value
            elif key == "model_engine":
                # Store as enum value for consistency
                data["model_engine"] = value.value
            elif key == "conversation":
                # Use existing conversation serialization
                data["conversation"] = value._root_dict()
                data["conversation_cursor"] = value._path_from_root()
            elif key == "tool_handler":
                # For deepcopy, preserve the tool_handler by reference using dill
                # This avoids circular reference issues and is more efficient
                try:
                    pickled = dill.dumps(value)
                    encoded = base64.b64encode(pickled).decode("ascii")
                    data["tool_handler"] = {"__dill_preserved__": True, "data": encoded, "type": "ToolHandler"}
                except Exception as e:
                    # If dill fails, fall back to dict serialization without globals
                    import warnings

                    warnings.warn(f"Could not dill-preserve tool_handler, falling back to dict serialization: {e}")
                    data["tool_handler"] = value.to_dict(for_persistence=False)
            elif isinstance(value, (str, int, float, bool, list, dict, type(None))):
                # JSON-safe primitives - store directly
                data[key] = value
            else:
                # Complex object - try to preserve with dill
                try:
                    pickled = dill.dumps(value)
                    encoded = base64.b64encode(pickled).decode("ascii")
                    data[key] = {"__dill_preserved__": True, "data": encoded, "type": type(value).__name__}
                except Exception as e:
                    # If dill fails, log warning and skip
                    # This is acceptable for deepcopy - the object will be missing
                    # but won't cause silent corruption
                    import warnings

                    warnings.warn(
                        f"Could not preserve attribute '{key}' of type {type(value).__name__} "
                        f"during deepcopy: {e}. Attribute will be omitted from copy."
                    )

        # Add metadata
        data["bot_class"] = self.__class__.__name__

        return data

    def _serialize(self) -> dict:
        """Serialize the bot's state to a dictionary for disk storage.

        This is the core serialization logic for save()/load() operations.
        Converts the bot's state into a JSON-serializable dictionary.
        Uses strict validation - only known, JSON-safe attributes are serialized.

        Returns:
            dict: Serialized bot state (JSON-safe)

        Note:
            - API keys are not serialized for security
            - Callbacks are not serialized (environment-specific)
            - Wrapped respond method is not serialized (will use class method on load)
            - Uses hybrid serialization for tool handlers (see tool_handling.md)
            - For deepcopy operations, use _serialize_for_deepcopy() instead

        Raises:
            ValueError: If unexpected non-JSON-serializable attributes are found
        """
        # Collect all instance attributes (excluding private ones)
        data = {key: value for key, value in self.__dict__.items() if not key.startswith("_")}

        # Remove attributes that should never be serialized
        data.pop("api_key", None)
        data.pop("mailbox", None)
        data.pop("callbacks", None)  # Callbacks are environment-specific, not serialized
        data.pop("respond", None)  # Wrapped respond method (from make_bot_interruptible), not serialized

        # Add metadata
        data["bot_class"] = self.__class__.__name__
        data["model_engine"] = self.model_engine.value
        data["conversation"] = self.conversation._root_dict()
        # The cursor isn't always the last-reply leaf (e.g. after a branch_self graft),
        # so save where it is and restore it on load.
        data["conversation_cursor"] = self.conversation._path_from_root()

        # Preserve tracing state
        if hasattr(self, "_tracing_enabled"):
            data["enable_tracing"] = self._tracing_enabled

        # Serialize tool handler
        data["tool_handler"] = self.tool_handler.to_dict()

        # Validate that all remaining attributes are JSON-serializable
        # This prevents silent data corruption
        for key, value in list(data.items()):
            if key in ("bot_class", "model_engine", "conversation", "conversation_cursor", "tool_handler", "enable_tracing"):
                # These are handled specially above
                continue

            if not isinstance(value, (str, int, float, bool, list, dict, type(None))):
                # Found a non-JSON-serializable attribute
                # This is likely a bug - we should know about all bot attributes
                raise ValueError(
                    f"Cannot serialize attribute '{key}' of type {type(value).__name__}. "
                    f"Bot attributes must be JSON-serializable for save/load operations. "
                    f"If this is a legitimate attribute, add explicit handling for it in _serialize()."
                )

        return data

    @classmethod
    def _deserialize_from_deepcopy(cls, state: dict, api_key: Optional[str] = None) -> "Bot":
        """Deserialize a bot from a deepcopy state dictionary.

        Reconstructs a bot instance from a state created by _serialize_for_deepcopy().
        Handles dill-preserved complex objects.

        Parameters:
            state (dict): Serialized bot state from _serialize_for_deepcopy()
            api_key (Optional[str]): API key to use

        Returns:
            Bot: Reconstructed bot instance

        Note:
            - Restores dill-preserved complex objects
            - Restores callbacks for branch operations
            - Uses existing _deserialize() for most of the work
        """
        import base64

        try:
            import dill
        except ImportError:
            # Fallback to regular deserialization if dill not available
            return cls._deserialize(state, api_key)

        # Extract preserved callbacks before processing
        preserved_callbacks = state.pop("_callbacks_preserved", None)

        # Extract and restore dill-preserved objects
        restored_state = {}
        dill_preserved = {}

        for key, value in state.items():
            if isinstance(value, dict) and value.get("__dill_preserved__"):
                # This is a dill-preserved object - restore it
                try:
                    pickled = base64.b64decode(value["data"].encode("ascii"))
                    dill_preserved[key] = dill.loads(pickled)
                except Exception as e:
                    # If dill restoration fails, skip this attribute
                    import warnings

                    warnings.warn(
                        f"Could not restore dill-preserved attribute '{key}': {e}. "
                        f"Attribute will be omitted from restored bot."
                    )
            else:
                restored_state[key] = value

        # Check if tool_handler was dill-preserved
        if "tool_handler" in dill_preserved:
            # Tool handler was preserved by dill - use it directly
            # We'll add it to the bot after construction
            tool_handler_preserved = dill_preserved.pop("tool_handler")
        else:
            tool_handler_preserved = None

        # Use regular deserialization for the base bot
        bot = cls._deserialize(restored_state, api_key)

        # If tool_handler was dill-preserved, replace the deserialized one
        if tool_handler_preserved is not None:
            bot.tool_handler = tool_handler_preserved

        # Add back any other dill-preserved attributes
        for key, value in dill_preserved.items():
            setattr(bot, key, value)

        # Restore callbacks if they were preserved (for deepcopy operations)
        if preserved_callbacks is not None:
            bot.callbacks = preserved_callbacks

        return bot

    @classmethod
    def _deserialize(cls, data: dict, api_key: Optional[str] = None) -> "Bot":
        """Deserialize a bot from a dictionary.

        This is the core deserialization logic extracted from load().
        Reconstructs a bot instance from a serialized state dictionary.

        Parameters:
            data (dict): Serialized bot state
            api_key (Optional[str]): API key to use (overrides any saved key)

        Returns:
            Bot: Reconstructed bot instance

        Note:
            - API keys must be provided (not stored in serialized data)
            - Callbacks must be injected after deserialization
            - Uses hybrid deserialization for tool handlers (see tool_handling.md)
        """
        # Backwards-compatibility map for legacy model IDs
        LEGACY_MODEL_MAP = {
            "claude-haiku-4-5-20251015": "claude-haiku-4-5",
            # Add other legacy mappings as needed
        }

        # Map legacy model IDs to current enum values
        model_engine_value = data["model_engine"]
        if model_engine_value in LEGACY_MODEL_MAP:
            model_engine_value = LEGACY_MODEL_MAP[model_engine_value]

        # Try to load the exact bot class if saved, otherwise fall back to engine-based lookup
        if "bot_class" in data:
            # Try to import the bot class from common locations
            bot_class = None
            class_name = data["bot_class"]

            # Try common module paths
            for module_path in [
                "bots.testing.mock_bot",
                "bots.foundation.openai_bots",
                "bots.foundation.anthropic_bots",
                "bots.foundation.gemini_bots",
                "bots.foundation.base",
            ]:
                try:
                    module = importlib.import_module(module_path)
                    if hasattr(module, class_name):
                        bot_class = getattr(module, class_name)
                        break
                except (ImportError, AttributeError):
                    continue

            # Fall back to engine-based lookup if class not found
            if bot_class is None:
                bot_class = Engines.get_bot_class(Engines(model_engine_value))
        else:
            bot_class = Engines.get_bot_class(Engines(model_engine_value))

        init_params = inspect.signature(bot_class.__init__).parameters
        constructor_args = {k: v for k, v in data.items() if k in init_params}
        # A saved bot may use a model that has since been retired. Load it anyway so the
        # conversation and tools stay accessible; the user can then switch models.
        with allow_retired_models():
            bot = bot_class(**constructor_args)
        bot.api_key = api_key if api_key is not None else None

        if "tool_handler" in data:
            tool_handler_class = data["tool_handler"]["class"]
            module_name, class_name = tool_handler_class.rsplit(".", 1)
            module = importlib.import_module(module_name)
            actual_class = getattr(module, class_name)
            bot.tool_handler = actual_class().from_dict(data["tool_handler"])
            # Restore bot reference in tool_handler so callbacks can be invoked
            bot.tool_handler.bot = bot

        # Callbacks are not deserialized - they are environment-specific and must be
        # injected after load (e.g., by CLI or by tools like branch_self)

        # Exclusion list: keys that should not be set as instance attributes
        # - constructor_args: already used in bot construction
        # - conversation, tool_handler, tools, callbacks: handled specially
        # - bot_class, model_engine, enable_tracing: metadata keys from _serialize
        # - respond: method name that should never be an instance attribute
        excluded_keys = (
            "conversation",
            "conversation_cursor",
            "tool_handler",
            "tools",
            "callbacks",
            "bot_class",
            "model_engine",
            "enable_tracing",
            "respond",
        )

        for key, value in data.items():
            if key not in constructor_args and key not in excluded_keys:
                setattr(bot, key, value)

        if "conversation" in data and data["conversation"]:
            node_class = Engines.get_conversation_node_class(data["conversation"]["node_class"])
            root = node_class._from_dict(data["conversation"])
            cursor = root._follow_path(data.get("conversation_cursor"))
            if cursor is None:
                # Older saves have no cursor: follow the last reply down to a leaf.
                cursor = root
                while cursor.replies:
                    cursor = cursor.replies[-1]
            bot.conversation = cursor

        return bot

    def __getstate__(self):
        """Support for pickle and deepcopy.

        Returns the bot's state as a picklable dictionary.
        Uses _serialize_for_deepcopy() which preserves complex objects
        like wrapped methods using dill.

        For deepcopy operations (e.g., in branch_self), this preserves:
        - Wrapped methods (e.g., from make_bot_interruptible)
        - Callbacks
        - Other complex state

        Returns:
            dict: Serialized bot state (dill-preserved)
        """
        return self._serialize_for_deepcopy()

    def __setstate__(self, state):
        """Support for pickle and deepcopy.

        Reconstructs the bot from a pickled state dictionary.
        Uses _deserialize_from_deepcopy() which handles dill-preserved
        complex objects.

        For deepcopy operations (e.g., in branch_self), this restores:
        - Wrapped methods (e.g., from make_bot_interruptible)
        - Callbacks
        - Other complex state

        Parameters:
            state (dict): Serialized bot state from __getstate__
        """
        # _deserialize_from_deepcopy is a classmethod that returns a new bot instance
        # We need to transfer its state to self
        temp_bot = self.__class__._deserialize_from_deepcopy(state, api_key=state.get("api_key"))

        # Copy all attributes from temp_bot to self
        self.__dict__.update(temp_bot.__dict__)

    def __deepcopy__(self, memo):
        """Custom deepcopy implementation that handles circular references.

        This method properly handles the circular references created by tool
        functions with _bot parameter injection. We manually copy each attribute,
        using special handling for the tool_handler to avoid circular refs.

        Parameters:
            memo (dict): Deepcopy memo dict to track already-copied objects

        Returns:
            Bot: A deep copy of this bot

        Note:
            - Handles tool_handler circular references properly
            - Preserves all bot state including conversation and tools
            - Callbacks are not copied (they're environment-specific)
            - Wrapped respond method (from make_bot_interruptible) is skipped
        """
        import copy as copy_module

        # Check if we've already copied this object (prevents infinite recursion)
        if id(self) in memo:
            return memo[id(self)]

        # Create a new instance without calling __init__
        cls = self.__class__
        new_bot = cls.__new__(cls)

        # Register in memo immediately to prevent infinite recursion
        memo[id(self)] = new_bot

        # Manually copy each attribute
        for key, value in self.__dict__.items():
            if key == "tool_handler":
                # For tool_handler, use save/load mechanism to avoid circular refs
                # This properly serializes tools without hitting circular references
                tool_handler_dict = value.to_dict(for_persistence=True, json_safe_globals=False)
                new_bot.tool_handler = value.__class__.from_dict(tool_handler_dict)
            elif key == "mailbox":
                # Mailbox will be reconstructed after all attributes are copied
                pass
            elif key == "callbacks":
                # Callbacks are environment-specific, don't deep copy
                new_bot.callbacks = value
            elif key == "api_key":
                # API key is just a string, copy directly
                new_bot.api_key = value
            elif key == "respond":
                # Skip wrapped respond method (from make_bot_interruptible)
                # The class method will be used instead
                # This avoids issues with closures that reference the original bot
                pass
            else:
                # For everything else, use standard deepcopy
                try:
                    new_bot.__dict__[key] = copy_module.deepcopy(value, memo)
                except Exception:
                    # If deepcopy fails, just copy the reference
                    new_bot.__dict__[key] = value

        # Reconstruct mailbox - create a new instance of the same type as the original
        if hasattr(self, "mailbox") and self.mailbox is not None:
            mailbox_class = type(self.mailbox)
            new_bot.mailbox = mailbox_class()
        else:
            new_bot.mailbox = None

        # The rebuilt tool handler must point at the copy, so tools get `_bot` and callbacks
        if getattr(new_bot, "tool_handler", None) is not None:
            new_bot.tool_handler.bot = new_bot

        return new_bot

    @classmethod
    def load(cls, filepath: str, api_key: Optional[str] = None) -> "Bot":
        """Load a saved bot from a file.

        Use to restore a previously saved bot with its complete state,
        including conversation history, tools, and configuration.

        Parameters:
            filepath (str): Path to the .bot file to load
            api_key (Optional[str]): New API key to use, if different from saved

        Returns:
            Bot: Reconstructed bot instance with restored state

        Raises:
            FileNotFoundError: If the specified file doesn't exist
            ValueError: If the file contains invalid bot data

        Example:
            ```python
            # Save bot state
            bot.save("code_review_bot.bot")

            # Later, restore the bot
            bot = Bot.load("code_review_bot.bot", api_key="new_key")
            ```

        Note:
            - API keys are not saved for security
            - Callbacks are not restored (environment-specific, must be injected after load)
            - Tool functions are fully restored with their context
            - Conversation history is preserved exactly
        """
        # Read file
        with open(filepath, "r") as file:
            data = json.load(file)

        # Deserialize bot
        bot = cls._deserialize(data, api_key)

        # Set filename
        bot.filename = filepath

        return bot

    def save(self, filename: Optional[str] = None, quicksave: bool = False) -> str:
        """Save the bot's complete state to a file.

        Use to preserve the bot's entire state including:
        - Configuration and parameters
        - Conversation history
        - Tool definitions and context
        - System messages and role information

        Parameters:
            filename (Optional[str]): Name for the save file
                If None, generates name using bot name and timestamp
                Adds .bot extension if not present
            quicksave (bool): If True, saves to quicksave.bot (ephemeral working file)
                Quicksave doesn't update the tracked filename

        Returns:
            str: Path to the saved file

        Example:
            ```python
            # Save with generated name
            path = bot.save()  # e.g., "MyBot@2024-01-20_15-30-45.bot"

            # Save with specific name
            path = bot.save("code_review_bot")  # saves as "code_review_bot.bot"

            # Quicksave (autosave)
            path = bot.save(quicksave=True)  # saves as "quicksave.bot"
            ```

        Note:
            - API keys are not saved for security
            - Callbacks are not saved (environment-specific, must be injected on load)
            - Creates directories in path if they don't exist
            - Maintains complete tool context for restoration
        """
        # Determine filename
        if quicksave:
            filename = "quicksave.bot"
        elif filename is None:
            filename = getattr(self, "filename", None) or f"{self.name}@{formatted_datetime()}.bot"

        if not filename.endswith(".bot"):
            filename = filename + ".bot"

        # Create directory if needed
        directory = os.path.dirname(filename)
        if directory and (not os.path.exists(directory)):
            os.makedirs(directory)

        # Serialize bot state
        data = self._serialize()

        # Write to file
        with open(filename, "w") as file:
            json.dump(data, file, indent=1)

        # Update tracked filename (except for quicksaves)
        if not quicksave:
            self.filename = filename

        return filename

    def chat(self) -> None:
        """Start an interactive chat session with the bot.

        Use when you want to have a continuous conversation with the bot
        in the terminal. The session continues until '/exit' is entered.

        Features:
        - Simple text-based interface
        - Shows tool usage information
        - Maintains conversation context
        - Visual separators between messages

        Example:
            ```python
            bot.add_tools(my_tools)
            bot.chat()
            # You: Please analyze the code in main.py
            # Bot: I'll take a look...
            # Used Tool: view_file
            # ...
            ```

        Note:
            - Enter '/exit' to end the session
            - Tool usage is displayed if tools are available
            - State is saved according to autosave setting
        """
        separator = "\n---\n"
        print(separator)
        print('System: Chat started. Type "/exit" to exit.')
        uinput = ""
        while uinput != "/exit":
            print(separator)
            uinput = input("You: ")
            if uinput is None or uinput == "/exit":
                break
            print(separator)
            print(f"{self.name}: {self.respond(uinput)}")
            print(separator)
            if self.tool_handler:
                for request in self.tool_handler.get_requests():
                    tool_name, _ = self.tool_handler.tool_name_and_input(request)
                    print(f"Used Tool: {tool_name}")
                    print(separator)

    def __mul__(self, other: int) -> List["Bot"]:
        """Create multiple copies of this bot.

        Use when you need multiple instances of the same bot configuration,
        for example when running parallel operations.

        Parameters:
            other (int): Number of copies to create

        Returns:
            List[Bot]: List of independent bot copies

        Example:
            ```python
            # Create 3 identical bots
            bots = base_bot * 3

            # Use in parallel operations
            results = [bot.respond("Hello") for bot in bots]
            ```

        Note:
            - Each copy is completely independent
            - Copies include all configuration and tools
            - Callbacks are preserved and shared across copies
        """
        if isinstance(other, int):
            # Store callbacks and api_key before deepcopy (they may not be deepcopy-able)
            original_callbacks = self.callbacks
            original_api_key = self.api_key

            # Temporarily remove callbacks for deepcopy
            self.callbacks = None

            # Create copies; restore the original's callbacks and api_key even if copying fails
            try:
                copies = [copy.deepcopy(self) for _ in range(other)]
            finally:
                self.callbacks = original_callbacks
                self.api_key = original_api_key

            # Give every copy the same callbacks and api_key
            for bot_copy in copies:
                bot_copy.callbacks = original_callbacks
                bot_copy.api_key = original_api_key

            return copies
        raise NotImplementedError("Bot multiplication not defined for non-integer values")

    def __str__(self) -> str:
        """Create a human-readable string representation of the bot.

        Use when you need a detailed, formatted view of the bot's state,
        including conversation history and tool usage.

        Returns:
            str: Formatted string containing:
                - Bot metadata (name, role, model)
                - Complete conversation history with indentation
                - Tool calls and results
                - Available tool count

        Note:
            - Conversation is shown as a tree structure
            - Tool results are included with each message
            - Handles deep conversation trees with level indicators
            - Formats content for readable terminal output

        Example:
            ```python
            bot = MyBot("api_key")
            print(bot)  # Shows complete bot state
            ```
        """

        def format_conversation(node, level=0):
            """Format conversation node display with appropriate indentation and width constraints.

            Calculates display parameters for rendering conversation nodes in a hierarchical
            structure with level-based indentation and width limitations.

            Args:
                node: The conversation node to format.
                level (int): The hierarchical level of the node (0-based).

            Returns:
                tuple: A tuple containing (indent_str, available_width) where indent_str
                    is the spacing string for the current level and available_width is
                    the maximum character width available for content display.
            """
            display_level = min(level, 5)
            indent_size = 1
            marker_size = 4
            indent = " " * indent_size * display_level
            available_width = max(40, 80 - display_level * indent_size - marker_size)
            messages = []
            if hasattr(node, "role"):
                if node.role == "user":
                    base_name = "You"
                elif node.role == "assistant":
                    base_name = self.name
                else:
                    base_name = node.role.title()
            else:
                base_name = "System"
            if level > display_level:
                hidden_levels = level - display_level
                if hidden_levels <= 3:
                    depth_indicator = ">" * hidden_levels
                else:
                    depth_indicator = f">>>({hidden_levels})"
                name_display = f"{depth_indicator} {base_name}"
            else:
                name_display = base_name
            content = node.content if hasattr(node, "content") else str(node)
            wrapped_content = "\n".join(
                textwrap.wrap(content, width=available_width, initial_indent=indent + "│ ", subsequent_indent=indent + "│ ")
            )
            tool_info = []
            if hasattr(node, "tool_calls") and node.tool_calls:
                tool_info.append(f"{indent}│ Tool Calls:")
                for call in node.tool_calls:
                    if isinstance(call, dict):
                        tool_info.append(f"{indent}│   - {call.get('name', 'unknown')}")
            if hasattr(node, "tool_results") and node.tool_results:
                tool_info.append(f"{indent}│ Tool Results:")
                for result in node.tool_results:
                    if isinstance(result, dict):
                        tool_info.append(f"{indent}│   - {str(result.get('content', ''))[:available_width]}")
            if hasattr(node, "pending_results") and node.pending_results:
                tool_info.append(f"{indent}│ Pending Results:")
                for result in node.pending_results:
                    if isinstance(result, dict):
                        tool_info.append(f"{indent}│   - {str(result.get('content', ''))[:available_width]}")
                    else:
                        raise ValueError()
            messages.append(f"{indent}├─ {name_display}")
            messages.append(wrapped_content)
            if hasattr(node, "tool_calls") and node.tool_calls:
                messages.append(f"{indent}│ Tool Calls:")
                for call in node.tool_calls:
                    if isinstance(call, dict):
                        messages.append(f"{indent}│   - {call.get('name', 'unknown')}")
            if hasattr(node, "tool_results") and node.tool_results:
                messages.append(f"{indent}│ Tool Results:")
                for result in node.tool_results:
                    if isinstance(result, dict):
                        messages.append(f"{indent}│   - {str(result.get('content', ''))[:available_width]}")
            if hasattr(node, "pending_results") and node.pending_results:
                messages.append(f"{indent}│ Pending Results:")
                for result in node.pending_results:
                    if isinstance(result, dict):
                        messages.append(f"{indent}│   - {str(result.get('content', ''))[:available_width]}")
            messages.append(f"{indent}└" + "─" * 40)
            if hasattr(node, "replies") and node.replies:
                for reply in node.replies:
                    messages.extend(format_conversation(reply, level + 1))
            return messages

        lines = []
        lines.append("╔" + "═" * 12)
        lines.append(f"║ {self.name}")
        lines.append(f"║ Role: {self.role}")
        lines.append(f"║ Model: {self.model_engine.value}")
        if self.tool_handler:
            tool_count = len(self.tool_handler.tools)
            lines.append(f"║ Tools Available: {tool_count}")
        lines.append("╚" + "═" * 78 + "╝\n")
        if self.conversation:
            root = self.conversation
            while hasattr(root, "parent") and root.parent:
                if root.parent._is_empty() and len(root.parent.replies) == 1:
                    break
                root = root.parent
            lines.extend(format_conversation(root))
        return "\n".join(lines)
