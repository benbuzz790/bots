"""Anthropic-specific bot implementation for the bots framework.

This module provides the necessary classes to interact with Anthropic's
Claude models,
implementing the base bot interfaces with Anthropic-specific handling`nfor:
- Message formatting and conversation management
- Tool integration and execution
- Cache control for optimal context window usage
- API communication with retry logic

The main class is AnthropicBot, which provides a complete implementation
ready for
use with Anthropic's API. Supporting classes handle specific aspects of`nthe
Anthropic integration while maintaining the framework's abstractions.

Classes:
    AnthropicNode: Conversation node implementation for Anthropic's
        message format
    AnthropicToolHandler: Tool management for Anthropic's function
        calling format
    AnthropicMailbox: API communication handler with Anthropic-specific
        retry logic
    AnthropicBot: Main bot implementation for Anthropic's Claude models
    CacheController: Manages conversation history caching for context
        optimization
    NoCacheController: Sends no cache breakpoints, for one-shot prompts (cache="off")
"""

import inspect
import math
import os
import random
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import anthropic

from bots.foundation.base import (
    Bot,
    ConversationNode,
    Engines,
    Mailbox,
    ToolHandler,
    _metrics_bot_id,
    bot_step,
)

# Import OpenTelemetry tracing
try:
    from bots.observability.tracing import get_tracer

    tracer = get_tracer(__name__)
    TRACING_AVAILABLE = True
except ImportError:
    TRACING_AVAILABLE = False
    tracer = None

# Import OpenTelemetry metrics and cost calculator
try:
    from bots.observability import metrics
    from bots.observability.cost_calculator import calculate_cost

    METRICS_AVAILABLE = True
except ImportError:
    METRICS_AVAILABLE = False
    metrics = None
    calculate_cost = None

# Import callbacks with graceful degradation
try:
    from bots.observability.callbacks import BotCallbacks
except ImportError:
    BotCallbacks = Any  # Fallback for type hints

# Set up logging
import logging


def _sdk_accepts_temperature() -> bool:
    """Whether the installed anthropic SDK still takes ``temperature``.

    SDK 2.x sends API version 2026-10-21, which rejects temperature/top_p/top_k
    on every model, and its ``Messages.create`` no longer has the parameter.
    """
    global _SDK_ACCEPTS_TEMPERATURE
    if _SDK_ACCEPTS_TEMPERATURE is None:
        try:
            from anthropic.resources.messages import Messages

            _SDK_ACCEPTS_TEMPERATURE = "temperature" in inspect.signature(Messages.create).parameters
        except (ImportError, AttributeError, TypeError, ValueError):
            _SDK_ACCEPTS_TEMPERATURE = True
    return _SDK_ACCEPTS_TEMPERATURE


_SDK_ACCEPTS_TEMPERATURE: Optional[bool] = None

logger = logging.getLogger(__name__)


_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504, 529}


def _add_thinking_and_effort(create_dict: Dict[str, Any], thinking: Optional[Dict[str, Any]], effort: Optional[str]) -> None:
    """Add the thinking and effort settings to a Messages request, each only if set.

    Both are top-level request parameters: ``thinking`` is sent unchanged, and ``effort``
    goes into ``output_config``, merged with any ``output_config`` already there. Model
    support is not checked: the API's 400 says what a model rejects. ``Messages.create``
    takes ``output_config`` from anthropic 0.77.0, the declared floor.
    """
    if thinking is not None:
        create_dict["thinking"] = thinking
    if effort is not None:
        output_config = dict(create_dict.get("output_config") or {})
        output_config["effort"] = effort
        create_dict["output_config"] = output_config


def _dropping_mismatched_thinking(create_dict: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The same request, asking the API to drop thinking blocks whose earlier context changed.

    Returns None if thinking is off, because the API rejects the setting then.
    """
    thinking = dict(create_dict.get("thinking") or {"type": "adaptive"})
    if thinking.get("type") not in ("adaptive", "enabled"):
        return None
    thinking["block_binding"] = {"prefix_mismatch_behavior": "drop_block"}
    headers = {**(create_dict.get("extra_headers") or {}), "anthropic-beta": "thinking-binding-controls-2026-08-01"}
    return {**create_dict, "thinking": thinking, "extra_headers": headers}


def _block_to_dict(block: Any) -> Dict[str, Any]:
    """A response content block as a JSON-safe dict, with every field the API returned."""
    if hasattr(block, "model_dump"):
        return block.model_dump(mode="json", exclude_none=True)
    return {key: value for key, value in vars(block).items() if value is not None}


def _usage_cost(model: str, usage: Any, is_batch: bool = False) -> float:
    """Dollars for one response's ``usage``, with 5-minute and 1-hour cache writes priced apart."""
    cache_creation_1h = getattr(getattr(usage, "cache_creation", None), "ephemeral_1h_input_tokens", 0)
    extra: Dict[str, Any] = {}
    if isinstance(cache_creation_1h, int) and cache_creation_1h:
        extra["cache_creation_1h_tokens"] = cache_creation_1h
    if is_batch:
        extra["is_batch"] = True
    return calculate_cost(
        provider="anthropic",
        model=model,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cache_creation_tokens=getattr(usage, "cache_creation_input_tokens", 0) or 0,
        cache_read_tokens=getattr(usage, "cache_read_input_tokens", 0) or 0,
        **extra,
    )


def _insert_cache_prefix(messages: List[Dict[str, Any]], prefix: str) -> None:
    """Put prefix before the last message's text, as a block with a 1-hour cache breakpoint."""
    if not prefix.strip():
        raise ValueError("cache_prefix must contain text")
    content = messages[-1]["content"]
    # Tool results must stay first in a user message, so the prefix goes after them.
    position = next((i for i, block in enumerate(content) if block.get("type") == "text"), len(content))
    content.insert(position, {"type": "text", "text": prefix, "cache_control": {"type": "ephemeral", "ttl": "1h"}})


def _is_transient_api_error(error: BaseException) -> bool:
    """Return True for API errors that may succeed on retry.

    Rate limits, overloaded (529) and 5xx responses, and connection failures are
    transient. Bad requests, auth and not-found errors, and plain Python
    exceptions are not, and are raised straight away.
    """
    if isinstance(error, (anthropic.RateLimitError, anthropic.InternalServerError, anthropic.APIConnectionError)):
        return True
    if isinstance(error, anthropic.APIStatusError):
        return getattr(error, "status_code", None) in _RETRYABLE_STATUS_CODES
    return False


class AnthropicNode(ConversationNode):
    """A conversation node implementation specific to Anthropic's API
    requirements.

    This class extends ConversationNode to handle Anthropic-specific
    message formatting,
    including proper handling of tool calls and results in the
    conversation tree.

    Attributes:
        Inherits all attributes from ConversationNode
    """

    def __init__(self, **kwargs: Any) -> None:
        """Initialize an AnthropicNode.

        Args:
            **kwargs: Arbitrary keyword arguments passed to parent class.
        """
        super().__init__(**kwargs)

    def _add_tool_results(self, results: List[Dict[str, Any]]) -> None:
        """Add tool execution results to the conversation node.

        For Anthropic bots, tool results need to either be in user nodes
        or stored as pending to be moved to the replies when a
        reply is added.

        Args:
            results: List of tool execution result dictionaries
        """
        if self.role == "user":
            super()._add_tool_results(results)
            self._sync_tool_context()
        else:
            # Deduplicate: existing pending results first, then new results (new ones win)
            existing_dict = {r.get("tool_use_id"): r for r in self.pending_results if r.get("tool_use_id")}
            new_dict = {r.get("tool_use_id"): r for r in results if r.get("tool_use_id")}

            # Merge with new results taking priority
            merged_dict = {**existing_dict, **new_dict}

            self.pending_results = list(merged_dict.values())

    def _build_messages(self) -> List[Dict[str, Any]]:
        """Build message list for Anthropic API.

        Constructs the message history in Anthropic's expected format,
        properly handling
        empty nodes and tool calls. Empty nodes are preserved in the structure but
        filtered from API messages.

        Returns:
            List of message dictionaries formatted for Anthropic's API
        """
        node = self
        conversation_dict = []
        while node:
            # node._sync_tool_context() Don't sync here either
            if not node._is_empty():
                entry = {"role": node.role}
                # The API rejects empty or whitespace-only text blocks.
                has_text = bool(node.content and node.content.strip())
                if getattr(node, "text_placeholder", False):
                    has_text = False  # "~" stood in for a reply that had only thinking
                content_list = [{"type": "text", "text": node.content}] if has_text else []
                # Thinking blocks come first in an assistant message, as the API returned them.
                thinking_blocks = getattr(node, "thinking_blocks", None) or []
                content_list = [dict(block) for block in thinking_blocks] + content_list
                if node.tool_calls:
                    for call in node.tool_calls:
                        sub_entry = {"type": "tool_use", **call}
                        content_list.append(sub_entry)
                if node.tool_results:
                    for result in node.tool_results:
                        sub_entry = {"type": "tool_result", **result}
                        content_list.insert(0, sub_entry)
                if not content_list:
                    # A message needs at least one block; "~" is the placeholder used elsewhere.
                    content_list = [{"type": "text", "text": "~"}]
                entry["content"] = content_list
                conversation_dict = [entry] + conversation_dict
            node = node.parent

        return conversation_dict


class AnthropicToolHandler(ToolHandler):
    """Tool handler implementation specific to Anthropic's API
    requirements.

    This class manages the conversion between Python functions and
    Anthropic's tool format,
    handling schema generation, request/response formatting, and error
    handling.
    """

    def __init__(self) -> None:
        """Initialize an AnthropicToolHandler."""
        super().__init__()

    def generate_tool_schema(self, func: Callable) -> Dict[str, Any]:
        """Generate Anthropic-compatible tool schema from a Python function.

        Args:
            func: The Python function to convert into a tool schema

        Returns:
            Dictionary containing the tool schema in Anthropic's format with:
                - name: The function name
                - description: The function's docstring
                - input_schema: Object describing expected parameters
        """
        sig: inspect.Signature = inspect.signature(func)
        doc: str = inspect.getdoc(func) or "No description provided."
        tool: Dict[str, Any] = {
            "name": func.__name__,
            "description": doc,
            "input_schema": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        }
        for param_name, param in sig.parameters.items():
            # Skip parameters starting with underscore (e.g., _bot)
            # These are injected by the framework and not meant for LLM
            if param_name.startswith("_"):
                continue

            tool["input_schema"]["properties"][param_name] = {"type": "string"}
            if param.default == inspect.Parameter.empty:
                tool["input_schema"]["required"].append(param_name)
        return tool

    def generate_request_schema(self, response: Any) -> List[Dict[str, Any]]:
        """Generate request schema from an Anthropic API response.

        Args:
            response: The raw response from Anthropic's API

        Returns:
            List of request schemas (multiple requests may be in one message)
        """
        requests: List[Dict[str, Any]] = []
        for block in response.content:
            if block.type == "tool_use":
                request = {attr: getattr(block, attr) for attr in ["type", "id", "name", "input"]}
                requests.append(request)
        return requests

    def tool_name_and_input(self, request_schema: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
        """Extract tool name and input parameters from a request schema.

        Args:
            request_schema: The request schema to parse

        Returns:
            Tuple containing:
                - tool name (str)
                - tool input parameters (dict)
        """
        tool_name: str = request_schema["name"]
        tool_input: Dict[str, Any] = request_schema["input"]
        return (tool_name, tool_input)

    def generate_response_schema(self, request: Dict[str, Any], tool_output_kwargs: Dict[str, Any]) -> Dict[str, Any]:
        """Generate response schema for tool execution results.

        Args:
            request: The original tool request
            tool_output_kwargs: The tool's execution results

        Returns:
            Dictionary containing the response in Anthropic's expected format
        """
        # The API accepts a string or a list of content blocks; anything else is a 400.
        content: Any = tool_output_kwargs
        is_block_list = isinstance(content, list) and content and all(isinstance(b, dict) and "type" in b for b in content)
        if not isinstance(content, str) and not is_block_list:
            content = str(content)
        response: Dict[str, Any] = {
            "type": "tool_result",
            "tool_use_id": request.get("id", "unknown id"),
            "content": content,
        }
        return response

    def generate_error_schema(self, request_schema: Optional[Dict[str, Any]], error_msg: str) -> Dict[str, Any]:
        """Generate an error response schema in Anthropic's format.

        Args:
            request_schema: Optional original request schema that caused the error
            error_msg: The error message to include

        Returns:
            Dictionary containing the error in Anthropic's expected format
        """
        return {
            "type": "tool_result",
            "tool_use_id": (request_schema.get("id", "unknown id") if request_schema else "unknown id"),
            "content": error_msg,
        }


class AnthropicMailbox(Mailbox):
    """Handles communication with Anthropic's API.

    This class manages message sending and response processing for
    Anthropic models,
    including retry logic for API errors and handling of incomplete
    responses.

    Attributes:
        last_message: Optional[Dict[str, Any]] - The last message sent/received
        client: Optional[anthropic.Anthropic] - The Anthropic API client instance
    """

    def __init__(self, verbose: bool = False):
        """Initialize an AnthropicMailbox.

        Args:
            verbose: Whether to enable verbose logging (default: False)
        """
        super().__init__()
        self.last_message: Optional[Dict[str, Any]] = None
        self.client: Optional[anthropic.Anthropic] = None
        # Model IDs that rejected an edited conversation; see _create_message
        self._drop_mismatched_thinking: Set[str] = set()

    def _create_message(self, create_dict: Dict[str, Any]) -> Any:
        """Send a request, recovering if the API rejects thinking blocks after an edit.

        A thinking block is valid only while the system prompt, tools and messages before it
        stay the same. Bots change those on purpose (remove_context, add_tools,
        set_system_message), and from Claude 5.6 the API answers with a 400. The request is
        then sent once more with the invalid blocks dropped. If that works, this mailbox's later
        requests to the same model drop them too.
        """
        model = create_dict["model"]
        if model in self._drop_mismatched_thinking:
            create_dict = _dropping_mismatched_thinking(create_dict) or create_dict
        try:
            return self.client.messages.create(**create_dict)
        except anthropic.BadRequestError as e:
            if model in self._drop_mismatched_thinking or "bound to a different conversation" not in str(e):
                raise
            retry_dict = _dropping_mismatched_thinking(create_dict)
            if retry_dict is None:
                raise
            logger.warning("Earlier turns changed; resending without the thinking blocks that no longer match")
            response = self.client.messages.create(**retry_dict)
            self._drop_mismatched_thinking.add(model)
            return response

    def build_request(
        self,
        bot: "AnthropicBot",
        conversation: Optional["AnthropicNode"] = None,
        cache_prefix: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Build the Messages API request body for a bot, without sending it.

        send_message() sends this body directly; bots.flows.batch puts the same body in a
        Message Batch.

        Args:
            bot: The bot whose model, settings, tools and system message to use
            conversation: The node to build the messages from (default: bot.conversation)
            cache_prefix: Text to place before the last message's own text, as a separate
                block that ends in a 1-hour cache breakpoint. It is then the only breakpoint
                in the request, whatever the bot's cache policy is: it covers the tools, the
                system message and the earlier messages too, and the API rejects a 5-minute
                breakpoint before a 1-hour one.

        Returns:
            Dict[str, Any]: The keyword arguments for ``client.messages.create``
        """
        node = bot.conversation if conversation is None else conversation
        tools: Optional[List[Dict[str, Any]]] = None
        cc = cache_controller_for(bot) if cache_prefix is None else NoCacheController()
        if bot.tool_handler and bot.tool_handler.tools:
            tools = bot.tool_handler.tools

            # Remove any existing cache_control from all tools to avoid duplicates
            for tool in tools:
                tool.pop("cache_control", None)

            # Add cache_control to the last tool only
            if cc.cache_tools:
                tools[-1]["cache_control"] = {"type": "ephemeral"}

        with bot_step(bot, "build_messages"):
            messages = cc.manage_cache_controls(node._build_messages())
        if cache_prefix is not None:
            _insert_cache_prefix(messages, cache_prefix)

        create_dict: Dict[str, Any] = {
            "model": bot.model_engine.value,
            "max_tokens": bot.max_tokens,
            "messages": messages,
        }

        thinking = getattr(bot, "thinking", None)
        thinking_on = thinking is not None and thinking.get("type") != "disabled"
        # The API rejects a non-default temperature while thinking is on.
        if bot.model_engine.supports_temperature and _sdk_accepts_temperature() and not thinking_on:
            create_dict["temperature"] = bot.temperature

        if bot.system_message:
            create_dict["system"] = bot.system_message

        if tools:
            create_dict["tools"] = tools

        _add_thinking_and_effort(create_dict, thinking, getattr(bot, "effort", None))
        return create_dict

    def _record_usage(self, bot: "AnthropicBot", response: Any, is_batch: bool = False) -> None:
        """Record the tokens and cost of one response; a failure here only logs a warning."""
        if not (METRICS_AVAILABLE and hasattr(response, "usage")):
            return
        try:
            usage = response.usage
            model = bot.model_engine.value
            bot_id = _metrics_bot_id(bot)
            # usage.input_tokens is the uncached part only. Consumers add
            # cached_tokens on top (total = input + output + cached), so
            # recording cache tokens in both would count them twice.
            cached_tokens = (getattr(usage, "cache_creation_input_tokens", 0) or 0) + (
                getattr(usage, "cache_read_input_tokens", 0) or 0
            )
            metrics.record_tokens(
                usage.input_tokens,
                usage.output_tokens,
                provider="anthropic",
                model=model,
                cached_tokens=cached_tokens,
                bot_id=bot_id,
            )
            cost = _usage_cost(model, usage, is_batch=is_batch)
            metrics.record_cost(cost, provider="anthropic", model=model, bot_id=bot_id)
        except Exception as e:
            logger.warning(f"Failed to record metrics: {e}")

    def send_message(
        self,
        bot: "AnthropicBot",
        timeout: float = 600.0,
        max_retries: int = 3,
        base_delay: float = 1.0,
        timeout_retries: int = 2,
        timeout_base_delay: float = 5.0,
    ) -> Any:
        """Send a message to the Anthropic API with retry logic.

        Handles API communication with exponential backoff for transient errors
        and special handling for timeout errors. Includes OpenTelemetry tracing
        when enabled.

        Args:
            bot: The AnthropicBot instance making the request
            timeout: Maximum time to wait for API response (default: 600s)
            max_retries: Maximum number of retry attempts for API errors
            base_delay: Base delay in seconds for exponential backoff
            timeout_retries: Number of retries specifically for timeout errors
            timeout_base_delay: Base delay for timeout retry attempts

        Returns:
            The API response object from Anthropic

        Raises:
            ValueError: If no API key is found
            anthropic.APITimeoutError: If request times out after retries
            Exception: If max retries are reached
        """
        # Check if tracing is enabled for this bot
        should_trace = TRACING_AVAILABLE and hasattr(bot, "_tracing_enabled") and bot._tracing_enabled

        if should_trace:
            span = tracer.start_span("mailbox.send_message")
            span.set_attribute("provider", "anthropic")
            span.set_attribute("model", bot.model_engine.value)
            span.set_attribute("timeout", timeout)
            span.set_attribute("max_retries", max_retries)
        else:
            span = None

        try:
            if span:
                span.add_event("mailbox.send.start")

            api_key: Optional[str] = bot.api_key
            if not api_key:
                api_key = os.getenv("ANTHROPIC_API_KEY")
                if not api_key:
                    logger.error("API key not found", extra={"provider": "anthropic"})
                    raise ValueError("Anthropic API key not found. Set up 'ANTHROPIC_API_KEY' environment variable.")

            # Initialize client with timeout
            self.client = anthropic.Anthropic(api_key=api_key, timeout=timeout)
            create_dict = self.build_request(bot)
            tools = create_dict.get("tools")
            bot_id = _metrics_bot_id(bot)

            if span:
                span.set_attribute("message_count", len(create_dict["messages"]))
                if tools:
                    span.set_attribute("tool_count", len(tools))

            # Retry loop with exponential backoff
            for attempt in range(max_retries):
                try:
                    if span:
                        span.add_event("api.call.attempt", {"attempt": attempt + 1})

                    api_start_time = time.time()
                    response = self._create_message(create_dict)

                    # Capture token usage and cost
                    if span and hasattr(response, "usage"):
                        span.set_attribute("input_tokens", response.usage.input_tokens)
                        span.set_attribute("output_tokens", response.usage.output_tokens)
                        # Add cache token attributes if present
                        if hasattr(response.usage, "cache_creation_input_tokens"):
                            span.set_attribute(
                                "cache_creation_input_tokens", response.usage.cache_creation_input_tokens
                            )  # noqa: E501
                        if hasattr(response.usage, "cache_read_input_tokens"):
                            span.set_attribute("cache_read_input_tokens", response.usage.cache_read_input_tokens)

                    # Calculate and record cost and metrics
                    self._record_usage(bot, response)

                    # Record API call metrics
                    if METRICS_AVAILABLE:
                        try:
                            api_duration = time.time() - api_start_time
                            metrics.record_api_call(
                                duration=api_duration,
                                provider="anthropic",
                                model=bot.model_engine.value,
                                status="success",
                                bot_id=bot_id,
                            )
                        except Exception as e:
                            logger.warning(f"Failed to record API metrics: {e}")

                    if span:
                        span.add_event("api.call.success")

                    return response

                except anthropic.APITimeoutError as e:
                    # Record timeout error metric
                    if METRICS_AVAILABLE:
                        try:
                            metrics.record_error(
                                error_type="APITimeoutError", provider="anthropic", operation="api_call", bot_id=bot_id
                            )
                        except Exception:
                            pass

                    # Special handling for timeout errors
                    if attempt < timeout_retries:
                        timeout_delay = timeout_base_delay * (attempt + 1)
                        logger.warning(
                            "API timeout, retrying",
                            extra={"attempt": attempt + 1, "delay": timeout_delay, "provider": "anthropic"},  # noqa: E501
                        )
                        if span:
                            span.add_event("api.timeout", {"attempt": attempt + 1, "delay": timeout_delay})
                        time.sleep(timeout_delay)
                        continue
                    else:
                        logger.exception(
                            "Max timeout retries reached",
                            extra={"timeout_retries": timeout_retries, "provider": "anthropic"},  # noqa: E501
                        )
                        if span:
                            span.record_exception(e)
                        raise

                except Exception as e:
                    # Only transient errors (rate limits, overload, 5xx, connection) are
                    # worth retrying; a bad request or auth error fails the same way again.
                    if not _is_transient_api_error(e):
                        logger.exception(
                            "Non-retryable API error",
                            extra={"error_type": e.__class__.__name__, "provider": "anthropic"},
                        )
                        if span:
                            span.record_exception(e)
                        raise
                    # Handle transient API errors with exponential backoff
                    if attempt >= max_retries - 1:
                        # Last attempt - log and raise
                        logger.exception(
                            "Max retries reached",
                            extra={
                                "error_type": e.__class__.__name__,
                                "provider": "anthropic",
                                "create_dict": str(create_dict),
                            },
                        )
                        if span:
                            span.record_exception(e)
                        raise

                    # Calculate exponential backoff delay
                    delay = base_delay * (2**attempt) + random.uniform(0, 1)
                    logger.warning(
                        "API error, retrying with exponential backoff",
                        extra={
                            "attempt": attempt + 1,
                            "error_type": e.__class__.__name__,
                            "delay": delay,
                            "provider": "anthropic",
                        },
                    )
                    if span:
                        span.add_event(
                            "api.error.retry",
                            {"attempt": attempt + 1, "error_type": e.__class__.__name__, "delay": delay},  # noqa: E501
                        )
                    time.sleep(delay)

        finally:
            if span:
                span.end()

    def process_response(self, response: Dict[str, Any], bot: "AnthropicBot") -> Tuple[str, str, Dict[str, Any]]:
        """Process the API response and handle incomplete responses.

        Manages continuation of responses that hit the max_tokens limit and
        extracts the relevant text and role information.

        Args:
            response: The API response to process
            bot: The AnthropicBot instance that made the request

        Returns:
            Tuple containing:
                - response text (str)
                - response role (str)
                - additional metadata (dict)

        Raises:
            anthropic.BadRequestError: If the API returns a 400 error
        """
        try:

            def should_continue(response) -> bool:
                """Determine if response continuation is needed.

                Args:
                    response: The Anthropic API response object

                Returns:
                    bool: True if the response was truncated and contains no
                    tool calls
                """
                return False  # FEATURE DISABLED - some weird interaction with max_tokens and
                # the new api makes this hang indefinitely
                return response.stop_reason == "max_tokens" and any(
                    isinstance(block, anthropic.types.ToolUseBlock) for block in response.content
                )

            response_text = "".join(block.text for block in response.content if block.type == "text" and block.text)
            data: Dict[str, Any] = {}
            # Keep thinking blocks, unchanged, so they go back in the assistant message on the
            # next request; the API requires them there when thinking is on and tools are used.
            thinking_blocks = [_block_to_dict(block) for block in response.content if block.type in THINKING_BLOCK_TYPES]
            if thinking_blocks:
                data["thinking_blocks"] = thinking_blocks
            if not response_text:
                response_text = "~"
                if thinking_blocks:
                    # Return "~" for display, but don't send an invented text block back
                    # next to the thinking blocks.
                    data["text_placeholder"] = True
                else:
                    response.content.insert(0, anthropic.types.TextBlock(text=response_text, type="text"))

            # while should_continue(response):
            #     if bot.conversation.role == "user":  # base case
            #         bot.conversation._add_reply(role="assistant", content=response.content[0].text)
            #     elif bot.conversation.role == "assistant":  # recursive case
            #         bot.conversation.content += response
            #     response = self.send_message(bot)

            # process the complete response
            response_role: str = response.role
        except anthropic.BadRequestError as e:
            if e.status_code == 400:
                pass
            raise e
        return (response_text, response_role, data)


class AnthropicBot(Bot):
    """
    A bot implementation using the Anthropic API.

    Use when you need to create a bot that interfaces with Anthropic's
    chat completion models.
    Provides a complete implementation with Anthropic-specific
    conversation management,
    tool handling, and message processing. Supports both simple chat
    interactions and
    complex tool-using conversations.

    Inherits from:
        Bot: Base class for all bot implementations, providing core
        conversation and tool management

    Attributes:
        api_key (str): Anthropic API key for authentication
        model_engine (Engines): The Anthropic model being used (e.g., GPT4)
        max_tokens (int): Maximum tokens allowed in completion responses
        temperature (float): Response randomness factor (0-1)
        thinking (Optional[dict]): ``thinking`` request setting, sent only if set
        effort (Optional[str]): ``output_config.effort`` level, sent only if set
        name (str): Instance name for identification
        role (str): Bot's role identifier
        role_description (str): Detailed description of bot's
            role/personality (for humans to read, not used in api)
        system_message (str): System-level instructions for the bot
        tool_handler (AnthropicToolHandler): Manages function calling capabilities
        conversation (AnthropicNode): Manages conversation history
        mailbox (AnthropicMailbox): Handles API communication
        autosave (bool): Whether to automatically save state after responses

    Example:
        ```python
        # Create a documentation expert bot
        bot = ChatGPT_Bot(
            model_engine=Engines.GPT4,
            temperature=0.3,
            role_description="a Python documentation expert"
        )

        # Add tools and use the bot
        bot.add_tool(my_function)
        response = bot.respond("Please help document this code.")

        # Save the bot's state for later use
        bot.save("doc_expert.bot")
        ```
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        model_engine: Engines = Engines.CLAUDE_SONNET_LATEST,
        max_tokens: int = 32000,
        temperature: float = 0.3,
        name: str = "Claude",
        role: str = "assistant",
        role_description: str = "a friendly AI assistant",
        autosave: bool = True,
        enable_tracing: Optional[bool] = None,
        callbacks: Optional[BotCallbacks] = None,  # type: ignore
        thinking: Optional[Dict[str, Any]] = None,
        effort: Optional[str] = None,
        cache: str = "auto",
    ):
        """Initialize an AnthropicBot.

        Args:
            api_key: Optional API key (will use ANTHROPIC_API_KEY env var if
            not provided)
            model_engine: The Anthropic model to use (default:
            CLAUDE_SONNET_LATEST, the newest Sonnet the API serves, looked up
            once per process; raises ModelResolutionError if that fails)
            max_tokens: Maximum tokens per response (default: 32000)
            temperature: Response randomness, 0-1 (default: 0.3)
            name: Bot's name (default: 'Claude')
            role: Bot's role (default: 'assistant')
            role_description: Description of bot's role (default: 'a friendly
            AI assistant')
            autosave: Whether to autosave state after responses (default: True,
            saves to cwd)
            enable_tracing: Enable OpenTelemetry tracing (default: None, uses global setting)
            callbacks: Optional callback system for progress/monitoring (default: None)
            thinking: The Messages API ``thinking`` setting, sent unchanged, for
            example ``{"type": "adaptive"}`` or ``{"type": "disabled"}``
            (default: None, not sent; the model's default applies)
            effort: Effort level, one of "low", "medium", "high", "xhigh" or
            "max", sent as ``output_config={"effort": ...}`` (default: None,
            not sent; the model's default applies). Which values a model
            accepts is left to the API, which returns a 400 for the rest.
            cache: Prompt-caching policy, a key of ``CACHE_CONTROLLERS``:
            "auto" (default) places cache breakpoints with CacheController;
            "off" sends none (NoCacheController). Use "off" for one-shot
            prompts that are never sent again: a cache write costs 1.25x the
            input price and pays off only when a later call reads it.
        """
        if cache not in CACHE_CONTROLLERS:
            raise ValueError(f"cache must be one of {sorted(CACHE_CONTROLLERS)}, not {cache!r}")
        super().__init__(
            api_key,
            model_engine,
            max_tokens,
            temperature,
            name,
            role,
            role_description,
            conversation=AnthropicNode._create_empty(AnthropicNode),
            tool_handler=AnthropicToolHandler(),
            mailbox=AnthropicMailbox(),
            autosave=autosave,
            enable_tracing=enable_tracing,
            callbacks=callbacks,
        )

        # Set bot reference in tool_handler so callbacks can be invoked
        self.tool_handler.bot = self

        # Public attributes, so save/load and copies keep them (see Bot._serialize).
        self.thinking: Optional[Dict[str, Any]] = thinking
        self.effort: Optional[str] = effort
        self.cache: str = cache


# class AnthropicTools:

#     def web_search():
#         """Returns the web search schema to be directly appended to the
#         tools block"""
#         return {
#             "type": "web_search_20250305",
#             "name": "web_search",
#             "max_uses": 10,
#         }

#     # def text_editor():
#     #     """Returns the text editor schema to be directly appended to the
#     #     tools block"""
#     #     return {
#     #         "type": "text_editor_20250429",
#     #         "name": "str_replace_based_edit_tool"
#     #     }


# Anthropic content block types used for tool calls and their results.
TOOL_BLOCK_TYPES = ("tool_use", "tool_result")
# Thinking blocks are sent back unchanged and cannot carry cache_control.
THINKING_BLOCK_TYPES = ("thinking", "redacted_thinking")


class CacheController:
    """Manages cache control directives in Anthropic message histories.

    This class handles the placement and management of cache control
    markers in the
    conversation history to optimize context window usage. It ensures
    that cache
    control directives are properly placed and don't interfere with
    tool operations.

    The controller maintains a balance between preserving important context and
    allowing older messages to be cached or dropped when the context
    window fills up.

    The default policy (``cache="auto"`` on AnthropicBot). Subclasses set
    another policy; ``CACHE_CONTROLLERS`` maps each policy name to its class.
    """

    cache_tools = True  # mark the last tool definition as a cache breakpoint

    def find_cache_control_positions(self, messages: List[Dict[str, Any]]) -> List[int]:
        """Find positions of all cache control directives in the message history.

        Args:
            messages: List of message dictionaries to search

        Returns:
            List of indices where cache control directives are found
        """
        positions = []
        for idx, msg in enumerate(messages):
            content = msg.get("content", None)
            if isinstance(content, list):
                for item in content:
                    if isinstance(item, dict) and "cache_control" in item:
                        positions.append(idx)
                        break
            elif isinstance(content, dict) and "cache_control" in content:
                positions.append(idx)
            tool_calls = msg.get("tool_calls", None)
            if tool_calls:
                for tool_call in tool_calls:
                    if isinstance(tool_call, dict) and tool_call.get("cache_control"):
                        positions.append(idx)
                        break
        return sorted(list(set(positions)))

    def should_add_cache_control(
        self,
        total_messages: int,
        last_control_pos: int,
        threshold: float = 5.0,
    ) -> bool:
        """Determine if a new cache control directive should be added.

        Args:
            total_messages: Total number of messages in history
            last_control_pos: Position of the last cache control directive
            threshold: Growth factor for determining new control placement
            (default: 5.0)

        Returns:
            True if a new cache control directive should be added
        """
        required_length = last_control_pos * (1 + threshold)
        return total_messages >= math.ceil(required_length)

    def shift_cache_control_out_of_tool_block(self, messages: List[Dict[str, Any]], position: int) -> int:
        """Move cache control directives out of tool-related message blocks.

        Cache controls should not be placed within tool call or result
        blocks as this
        can interfere with tool operation. This method finds the nearest
        safe position
        to move the cache control directive to.

        Args:
            messages: List of messages to modify
            position: Current position of the cache control directive

        Returns:
            New position where the cache control directive was moved to
        """
        if position >= len(messages):
            return position
        if self._is_tool_only(messages[position]):
            new_position = position + 1
            while new_position < len(messages):
                if not self._is_tool_only(messages[new_position]):
                    self.remove_cache_control_at_position(messages, position)
                    self.insert_cache_control(messages, new_position)
                    return new_position
                new_position += 1
            new_position = position - 1
            while new_position >= 0:
                if not self._is_tool_only(messages[new_position]):
                    self.remove_cache_control_at_position(messages, position)
                    self.insert_cache_control(messages, new_position)
                    return new_position
                new_position -= 1
        return position

    @staticmethod
    def _is_tool_only(message: Dict[str, Any]) -> bool:
        """True when a message has tool blocks ("tool_use"/"tool_result") and no other block.

        Such a message has no text block to carry the cache control directive,
        so the directive is moved to the nearest message that has one.
        """
        content = message.get("content", None)
        if isinstance(content, dict):
            return content.get("type") in TOOL_BLOCK_TYPES
        if isinstance(content, list):
            # Thinking blocks can't carry the directive either, so they don't count as text.
            blocks = [item for item in content if isinstance(item, dict) and item.get("type") not in THINKING_BLOCK_TYPES]
            return bool(blocks) and all(item.get("type") in TOOL_BLOCK_TYPES for item in blocks)
        return False

    def insert_cache_control(self, messages: List[Dict[str, Any]], position: int) -> None:
        """Insert a cache control directive at the specified position.

        Args:
            messages: List of messages to modify
            position: Position where the cache control should be inserted
        """
        if position < 0 or position > len(messages):
            position = len(messages) - 1
        msg = messages[position]
        content = msg.get("content", None)
        if isinstance(content, str):
            msg["content"] = [
                {
                    "type": "text",
                    "text": content,
                    "cache_control": {"type": "ephemeral"},
                }
            ]
        elif isinstance(content, list):
            if not any(("cache_control" in item for item in content if isinstance(item, dict))):
                for item in content:
                    if isinstance(item, dict) and "type" in item:
                        if item["type"] not in TOOL_BLOCK_TYPES + THINKING_BLOCK_TYPES:
                            item["cache_control"] = {"type": "ephemeral"}
                            break
                else:
                    # Only tool blocks: the API also accepts cache_control on them, so use the
                    # last one rather than dropping the directive (shifting may move it later).
                    blocks = [
                        item for item in content if isinstance(item, dict) and item.get("type") not in THINKING_BLOCK_TYPES
                    ]
                    if blocks:
                        blocks[-1]["cache_control"] = {"type": "ephemeral"}
        elif isinstance(content, dict) and "cache_control" not in content:
            if content.get("type") not in TOOL_BLOCK_TYPES + THINKING_BLOCK_TYPES:
                content["cache_control"] = {"type": "ephemeral"}
        tool_calls = msg.get("tool_calls", None)
        if tool_calls:
            for tool_call in tool_calls:
                if isinstance(tool_call, dict):
                    tool_call.pop("cache_control", None)

    def remove_cache_control_at_position(self, messages: List[Dict[str, Any]], position: int) -> None:
        """Remove cache control directive at the specified position.

        Args:
            messages: List of messages to modify
            position: Position of the cache control to remove
        """
        if position < 0 or position >= len(messages):
            return
        msg = messages[position]
        content = msg.get("content", None)
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and "cache_control" in item:
                    del item["cache_control"]
        elif isinstance(content, dict) and "cache_control" in content:
            del content["cache_control"]
        tool_calls = msg.get("tool_calls", None)
        if tool_calls:
            for tool_call in tool_calls:
                if isinstance(tool_call, dict) and "cache_control" in tool_call:
                    del tool_call["cache_control"]

    def manage_cache_controls(self, messages: List[Dict[str, Any]], threshold: float = 5.0) -> List[Dict[str, Any]]:
        """Manage cache control directives across the entire message history.

        Use when you need to optimize the conversation context window by
        managing which
        parts of the conversation history can be cached or dropped.

        This method ensures proper placement and maintenance of cache control directives:
        - Prevents interference with tool operations
        - Limits the total number of cache controls

        Args:
            messages: List of messages to manage
            threshold: Growth factor for cache control placement (default: 5.0)

        Returns:
            Modified list of messages with properly managed cache controls
        """
        cache_control_positions = self.find_cache_control_positions(messages)
        if not cache_control_positions:
            initial_position = math.ceil(len(messages) * 0.75) - 1
            self.insert_cache_control(messages, initial_position)
            initial_position = self.shift_cache_control_out_of_tool_block(messages, initial_position)
            cache_control_positions = [initial_position]
        elif len(cache_control_positions) == 1:
            last_control_pos = cache_control_positions[0]
            new_pos = self.shift_cache_control_out_of_tool_block(messages, last_control_pos)
            if new_pos != last_control_pos:
                last_control_pos = new_pos
                cache_control_positions = [new_pos]
            if self.should_add_cache_control(len(messages), last_control_pos, threshold):
                new_position = math.ceil(len(messages) * threshold) - 1
                self.insert_cache_control(messages, new_position)
                new_position = self.shift_cache_control_out_of_tool_block(messages, new_position)
                cache_control_positions.append(new_position)
        else:
            updated_positions = []
            for pos in cache_control_positions:
                new_pos = self.shift_cache_control_out_of_tool_block(messages, pos)
                if new_pos not in updated_positions:
                    updated_positions.append(new_pos)
            cache_control_positions = sorted(updated_positions)
            last_control_pos = max(cache_control_positions)
            if self.should_add_cache_control(len(messages), last_control_pos, threshold):
                new_position = math.ceil(len(messages) * threshold) - 1
                self.insert_cache_control(messages, new_position)
                new_position = self.shift_cache_control_out_of_tool_block(messages, new_position)
                if cache_control_positions[0] != 0:
                    self.remove_cache_control_at_position(messages, cache_control_positions[0])
                    self.insert_cache_control(messages, 0)
                    self.shift_cache_control_out_of_tool_block(messages, 0)
                cache_control_positions = self.find_cache_control_positions(messages)
                if len(cache_control_positions) > 2:
                    for pos in cache_control_positions[2:]:
                        self.remove_cache_control_at_position(messages, pos)
        return messages


class NoCacheController(CacheController):
    """Sends no cache breakpoints: the ``cache="off"`` policy.

    For prompts sent once, where a cache write (1.25x input price) is never
    read back. Breakpoints already in the messages are removed, including those
    on blocks nested in a tool_result's content, and tools are left unmarked.
    Tool input data (a tool_use block's "input") is never touched.
    """

    cache_tools = False

    def manage_cache_controls(self, messages: List[Dict[str, Any]], threshold: float = 5.0) -> List[Dict[str, Any]]:
        """Return the messages with every cache_control directive removed.

        Args:
            messages: List of messages to send
            threshold: Unused; kept for the CacheController signature

        Returns:
            The same list, with no cache_control on any content block
        """
        for msg in messages:
            content = msg.get("content")
            if isinstance(content, list):
                for item in content:
                    if isinstance(item, dict):
                        item.pop("cache_control", None)
                        self._strip_tool_result_content(item)
            elif isinstance(content, dict):
                content.pop("cache_control", None)
                self._strip_tool_result_content(content)
        return messages

    @staticmethod
    def _strip_tool_result_content(block: Dict[str, Any]) -> None:
        """Remove cache_control from the blocks in a tool_result's content list."""
        if block.get("type") != "tool_result":
            return
        nested = block.get("content")
        if isinstance(nested, list):
            for sub in nested:
                if isinstance(sub, dict):
                    sub.pop("cache_control", None)


CACHE_CONTROLLERS: Dict[str, type] = {"auto": CacheController, "off": NoCacheController}


def cache_controller_for(bot: Any) -> CacheController:
    """The cache controller for a bot's ``cache`` policy ("auto" when unset, e.g. older saves)."""
    return CACHE_CONTROLLERS.get(getattr(bot, "cache", "auto"), CacheController)()
