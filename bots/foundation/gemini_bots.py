"""
Gemini-specific implementations of the bot framework components.

This module provides Gemini-specific implementations of conversation nodes,
tool handling, message processing, and the main bot class.

Key Components:
    - GeminiNode: Manages conversation history in Gemini's expected format
    - GeminiToolHandler: Handles function calling with Gemini's schema
    - GeminiMailbox: Manages API communication with Gemini
    - GeminiBot: Main bot implementation for Gemini models
"""

import base64
import json
import os
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

from google import genai
from google.genai import types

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

# Import BotCallbacks with fallback for type checking
try:
    from bots.observability.callbacks import BotCallbacks
except ImportError:
    # Fallback for type hints when callbacks module not available
    BotCallbacks = Any  # type: ignore

# Set up logging
import logging

logger = logging.getLogger(__name__)

# Maximum tool-call rounds handled inside one GeminiMailbox.process_response call.
MAX_TOOL_ROUNDS = 10


def _function_call_part(call: Dict[str, Any]) -> Dict[str, Any]:
    """Build a Gemini functionCall part from a stored tool call."""
    function_call: Dict[str, Any] = {"name": call.get("name"), "args": call.get("args") or {}}
    if call.get("id"):
        function_call["id"] = call["id"]
    part: Dict[str, Any] = {"functionCall": function_call}
    if call.get("thought_signature"):
        # Stored base64-encoded so the conversation stays JSON-serializable
        part["thoughtSignature"] = base64.b64decode(call["thought_signature"])
    return part


def _tool_result_record(request: Dict[str, Any], output: Dict[str, Any]) -> Dict[str, Any]:
    """Build a stored tool result: the Gemini functionResponse plus the keys base nodes require."""
    function_response: Dict[str, Any] = {"name": request.get("name", "unknown"), "response": output}
    if request.get("id"):
        function_response["id"] = request["id"]
    return {
        "role": "tool",
        # Gemini often sends calls without IDs. Fall back to the local ID that
        # generate_request_schema gives each such call, so two calls with the same
        # name and output still get distinct records: ConversationNode merges
        # results with identical content, which would drop one functionResponse.
        "tool_call_id": request.get("id") or request.get("local_id") or "unknown",
        "content": json.dumps(output, default=str),
        "functionResponse": function_response,
    }


def _token_count(value: Any) -> int:
    """A usage field as a token count: 0 when it is absent (None) or not a non-negative int."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def _response_text(response: Any) -> str:
    """Join the text parts of the first candidate, ignoring function-call parts."""
    try:
        parts = response.candidates[0].content.parts or []
    except Exception:
        return ""
    return "".join(p.text for p in parts if getattr(p, "text", None) and not getattr(p, "thought", False))


class GeminiNode(ConversationNode):
    """
    Conversation node implementation for Gemini's chat format.
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)

    def _build_messages(self) -> List[Any]:
        # Gemini expects a consistent structure with role and parts for all messages
        # We'll traverse from root to current node, collecting messages
        messages = []
        node = self
        stack = []
        while node:
            if not node._is_empty():
                stack.append(node)
            node = node.parent

        for n in reversed(stack):
            if n.role == "user":
                if n.content:
                    messages.append({"role": "user", "parts": [{"text": n.content}]})
            elif n.role == "assistant":
                # Gemini uses "model" instead of "assistant"
                parts: List[Dict[str, Any]] = []
                # "~" is the placeholder for a tool-call-only turn; don't send it as text
                if n.content and not (n.tool_calls and n.content == "~"):
                    parts.append({"text": n.content})
                for call in n.tool_calls:
                    parts.append(_function_call_part(call))
                if parts:
                    messages.append({"role": "model", "parts": parts})
                # Tool results answer this turn's calls; Gemini expects them in a user turn
                result_parts = [
                    {"functionResponse": r["functionResponse"]}
                    for r in n.tool_results
                    if isinstance(r, dict) and "functionResponse" in r
                ]
                if result_parts:
                    messages.append({"role": "user", "parts": result_parts})
            elif n.role == "function":
                # Legacy format (older saved bots): one node per function response
                # Parse the function response and add as structured part
                try:
                    func_data = json.loads(n.content)
                    # Function responses are sent as user messages with functionResponse parts
                    messages.append({"role": "user", "parts": [func_data]})
                except (json.JSONDecodeError, KeyError):
                    # Fallback to simple text content if parsing fails
                    messages.append({"role": "user", "parts": [{"text": n.content}]})
        return messages


class GeminiToolHandler(ToolHandler):
    """
    Tool handler for Gemini's function calling format.
    """

    def generate_tool_schema(self, func: Callable) -> Dict[str, Any]:
        # Generate a JSON Schema for the function
        """Generate a JSON schema representation for a given function.

        Creates a structured schema containing the function's name, description,
        and parameter specifications suitable for tool registration or API documentation.

        Args:
            func (Callable): The function to generate a schema for.

        Returns:
            Dict[str, Any]: A dictionary containing the function's schema with 'name',
                'description', and 'parameters' fields.
        """
        schema = {
            "name": func.__name__,
            "description": func.__doc__ or "No description provided.",
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        }
        import inspect

        sig = inspect.signature(func)
        for param_name, param in sig.parameters.items():
            # Skip parameters starting with underscore (e.g., _bot)
            # These are injected by the framework and not meant for LLM
            if param_name.startswith("_"):
                continue

            schema["parameters"]["properties"][param_name] = {
                "type": "string",
                "description": f"Parameter: {param_name}",
            }
            if param.default == inspect.Parameter.empty:
                schema["parameters"]["required"].append(param_name)
        return schema

    def generate_request_schema(self, response: Any) -> List[Dict[str, Any]]:
        # Extract function calls from Gemini response
        """Extracts function call schemas from a Gemini API response.

        Parses the response object to identify and extract function call information
        from all candidates, converting them into a standardized schema format.

        Args:
            response (Any): The response object from Gemini API containing candidates
                with potential function calls.

        Returns:
            List[Dict[str, Any]]: A list of dictionaries representing the extracted
                function call schemas. Each dictionary contains the structured
                function call information.
        """
        calls = []
        try:
            candidates = response.candidates if hasattr(response, "candidates") else []
            for cand in candidates:
                parts = cand.content.parts if hasattr(cand.content, "parts") else []
                for part in parts:
                    if hasattr(part, "function_call") and part.function_call:
                        call: Dict[str, Any] = {
                            "name": part.function_call.name,
                            "args": dict(part.function_call.args or {}),
                        }
                        if getattr(part.function_call, "id", None):
                            call["id"] = part.function_call.id
                        else:
                            # Only for our bookkeeping (see _tool_result_record); never sent
                            # to Gemini, since _function_call_part only copies a real "id".
                            call["local_id"] = f"local_{uuid.uuid4().hex}"
                        signature = getattr(part, "thought_signature", None)
                        if signature:
                            call["thought_signature"] = base64.b64encode(signature).decode("ascii")
                        calls.append(call)
        except Exception:
            pass
        return calls

    def tool_name_and_input(self, request_schema: Dict[str, Any]) -> Tuple[Optional[str], Dict[str, Any]]:
        """Extract tool name and input arguments from a request schema dictionary.

        Args:
            request_schema (Dict[str, Any]): Dictionary containing tool request information
                with optional 'name' and 'args' keys.

        Returns:
            Tuple[Optional[str], Dict[str, Any]]: A tuple containing the tool name
                (None if not found or empty schema) and the arguments dictionary
                (empty dict if 'args' key not present).
        """
        if not request_schema:
            return (None, {})
        return (
            request_schema.get("name"),
            request_schema.get("args", {}),
        )

    def generate_response_schema(self, request: Dict[str, Any], tool_output_kwargs: Dict[str, Any]) -> Dict[str, Any]:
        # Return a string result for Gemini
        """Generate a response schema for tool output in Gemini format.

        Args:
            request (Dict[str, Any]): The original tool request containing metadata.
            tool_output_kwargs (Dict[str, Any]): The tool execution output parameters.

        Returns:
            Dict[str, Any]: A functionResponse record, stored on the assistant node and
                sent back to Gemini as a functionResponse part.
        """
        output = tool_output_kwargs if isinstance(tool_output_kwargs, dict) else {"result": str(tool_output_kwargs)}
        return _tool_result_record(request, output)

    def generate_error_schema(self, request_schema: Optional[Dict[str, Any]], error_msg: str) -> Dict[str, Any]:
        """Generate an error response schema for tool calls.

        Creates a standardized error response dictionary that follows the tool call format,
        including the original request ID for proper error tracking.

        Args:
            request_schema: Optional dictionary containing the original request data,
                expected to have an 'id' field. If None, 'unknown' is used as fallback.
            error_msg: The error message to include in the response content.

        Returns:
            Dict[str, Any]: A functionResponse record carrying the error message.
        """
        return _tool_result_record(request_schema or {}, {"error": error_msg})


class GeminiMailbox(Mailbox):
    """
    Mailbox implementation for Gemini API communication.
    """

    def __init__(self, api_key: Optional[str] = None):
        super().__init__()
        self.api_key = api_key or os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY")
        # Without a key, defer the client to the first send: copies (branch_self, subagent)
        # and Bot.load build the mailbox before the bot's own api_key is set, like the
        # Anthropic mailbox, which also reads bot.api_key at send time.
        self.client = genai.Client(api_key=self.api_key) if self.api_key else None

    def _ensure_client(self, bot: Bot) -> None:
        """Create the client on first use, from this mailbox's key, the bot's, or the environment."""
        if self.client is not None:
            return
        api_key = self.api_key or getattr(bot, "api_key", None) or os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY")
        if not api_key:
            raise ValueError("Google Gemini API key not provided.")
        self.api_key = api_key
        self.client = genai.Client(api_key=api_key)

    def send_message(self, bot: Bot) -> Any:
        """Send a message to the Gemini API with metrics tracking.

        Args:
            bot: The GeminiBot instance making the request

        Returns:
            The API response object from Gemini
        """
        self._ensure_client(bot)
        with bot_step(bot, "build_messages"):
            messages = bot.conversation._build_messages()
        bot_id = _metrics_bot_id(bot)
        tools = bot.tool_handler.tools if bot.tool_handler else None
        tool_decls = []
        if tools:
            for t in tools:
                if "function" in t:
                    tool_decls.append(t["function"])
                else:
                    tool_decls.append(t)
        config = types.GenerateContentConfig(
            system_instruction=bot.system_message or None,
            max_output_tokens=bot.max_tokens,
            temperature=bot.temperature,
        )
        if tool_decls:
            config.tools = [types.Tool(function_declarations=tool_decls)]

        # Track API call timing
        api_start_time = time.time()

        try:
            response = self.client.models.generate_content(
                model=bot.model_engine,
                contents=messages,
                config=config,
            )

            # Record metrics if available
            if METRICS_AVAILABLE and hasattr(response, "usage_metadata"):
                try:
                    usage = response.usage_metadata

                    # prompt_token_count includes the tokens served from cached content, which
                    # are billed at a discount. Record and price the two parts separately, as
                    # the Anthropic bot does (input = uncached part, cached on top).
                    prompt_tokens = getattr(usage, "prompt_token_count", 0) or 0
                    output_tokens = getattr(usage, "candidates_token_count", 0) or 0
                    # Thinking tokens are reported apart from candidates_token_count and billed
                    # at the output rate ("Output price (including thinking tokens)" in the
                    # Gemini API pricing), so they count as output here.
                    output_tokens += _token_count(getattr(usage, "thoughts_token_count", 0))
                    cached_tokens = getattr(usage, "cached_content_token_count", 0)
                    if not isinstance(cached_tokens, int) or isinstance(cached_tokens, bool) or cached_tokens < 0:
                        cached_tokens = 0  # field absent (None) or not a count
                    cached_tokens = min(prompt_tokens, cached_tokens)
                    input_tokens = prompt_tokens - cached_tokens

                    model_name = str(bot.model_engine.value) if hasattr(bot.model_engine, "value") else str(bot.model_engine)
                    metrics.record_tokens(
                        input_tokens,
                        output_tokens,
                        provider="google",
                        model=model_name,
                        cached_tokens=cached_tokens,
                        bot_id=bot_id,
                    )

                    # Calculate and record cost
                    cost = calculate_cost(
                        provider="google",
                        model=model_name,
                        input_tokens=input_tokens,
                        output_tokens=output_tokens,
                        cache_read_tokens=cached_tokens,
                    )
                    metrics.record_cost(cost, provider="google", model=model_name, bot_id=bot_id)

                except Exception as e:
                    logger.warning(f"Failed to record metrics: {e}")

            # Record API call metrics
            if METRICS_AVAILABLE:
                try:
                    api_duration = time.time() - api_start_time
                    model_name = str(bot.model_engine.value) if hasattr(bot.model_engine, "value") else str(bot.model_engine)
                    metrics.record_api_call(
                        duration=api_duration, provider="google", model=model_name, status="success", bot_id=bot_id
                    )
                except Exception as e:
                    logger.warning(f"Failed to record API metrics: {e}")

            return response

        except Exception as e:
            # Record error metric
            if METRICS_AVAILABLE:
                try:
                    model_name = str(bot.model_engine.value) if hasattr(bot.model_engine, "value") else str(bot.model_engine)
                    metrics.record_error(error_type=type(e).__name__, provider="google", operation="api_call", bot_id=bot_id)

                    # Record failed API call
                    api_duration = time.time() - api_start_time
                    metrics.record_api_call(
                        duration=api_duration, provider="google", model=model_name, status="error", bot_id=bot_id
                    )
                except Exception:
                    pass

            logger.error(f"Gemini API error: {e}")
            raise

    def process_response(self, response: Any, bot: Bot, _recursion_depth: int = 0) -> Tuple[str, str, Dict[str, Any]]:
        """Process a Gemini response, running tool-call rounds until a text reply.

        Each tool round goes through the base ToolHandler, so tools run exactly once,
        receive ``_bot``, and trigger callbacks and metrics. Each round is stored as an
        assistant node holding its function calls and results, so the next request
        carries the functionCall turn before its functionResponse.

        After MAX_TOOL_ROUNDS rounds the loop stops and leaves the last response's
        requests on the handler, so Bot._cvsn_respond runs them once.

        Args:
            response (Any): The response object to process.
            bot (Bot): The bot instance containing the tool handler.
            _recursion_depth (int): Kept for backward compatibility; counts as rounds already used.

        Returns:
            Tuple[str, str, Dict[str, Any]]: The final text, the role, and a metadata dictionary.
        """
        handler = bot.tool_handler
        rounds = _recursion_depth
        while True:
            requests = handler.extract_requests(response)
            text = _response_text(response)
            if not requests or rounds >= MAX_TOOL_ROUNDS:
                return (text or "~", "assistant", {})
            bot.conversation = bot.conversation._add_reply(role="assistant", content=text or "~")
            # Results belong on the node that holds these calls. A tool such as branch_self
            # can move bot.conversation while it runs (and leave it moved if interrupted).
            calling_node = bot.conversation
            try:
                calling_node._add_tool_calls(requests)
                # Runs the tools and stores a result for every call, whenever Ctrl+C arrives
                # (during a tool, or after the tools but before the results are stored).
                handler.exec_requests_for(calling_node)
                bot._leave_nested_replies(calling_node)
            except KeyboardInterrupt:
                handler.store_interrupted_results(calling_node)
                raise
            handler.clear()
            # Through the bot, so on_api_call_start/on_api_call_error also fire for follow-up calls.
            response = bot._call_api() if hasattr(bot, "_call_api") else self.send_message(bot)
            rounds += 1


class GeminiBot(Bot):
    """
    Bot implementation using the Gemini API.
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        model_engine: Engines = Engines.GEMINI25_FLASH,
        max_tokens: int = 4096,
        temperature: float = 0.3,
        name: str = "bot",
        role: str = "assistant",
        role_description: str = "a friendly AI assistant",
        autosave: bool = True,
        enable_tracing: Optional[bool] = None,
        callbacks: Optional["BotCallbacks"] = None,
    ):
        """Initialize a GeminiBot.

        Sets up all necessary components for Google Gemini interaction.
        """
        super().__init__(
            api_key=api_key,
            model_engine=model_engine,
            max_tokens=max_tokens,
            temperature=temperature,
            name=name,
            role=role,
            role_description=role_description,
            tool_handler=GeminiToolHandler(),
            conversation=GeminiNode._create_empty(GeminiNode),
            mailbox=GeminiMailbox(api_key=api_key),
            autosave=autosave,
            enable_tracing=enable_tracing,
            callbacks=callbacks,
        )

        # Set bot reference in tool_handler so callbacks can be invoked
        self.tool_handler.bot = self
