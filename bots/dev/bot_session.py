"""
BotSession - Clean interface for bot interactions.
Provides a simple input(str) -> str interface that handles all command parsing,
session management, and bot lifecycle internally. Designed to be used both by
the CLI and programmatically by plugins like obsidian-vault-agent.
"""

import datetime
from typing import Callable, List, Optional

# Import all the handlers and context from CLI
from bots.dev.cli import (
    BackupHandler,
    CLIConfig,
    CLIContext,
    ConversationHandler,
    DynamicFunctionalPromptHandler,
    PromptHandler,
    StateHandler,
    SystemHandler,
    create_auto_stash,
)
from bots.flows import functional_prompts as fp
from bots.foundation.anthropic_bots import AnthropicBot
from bots.foundation.base import Bot, Engines
from bots.utils.interrupt_handler import run_interruptible

INSTANTIATION_DATE_PREFIX = "Instantiation date:"


def add_instantiation_date(bot: Bot, today: Optional[datetime.date] = None) -> None:
    """Add the instantiation date to the system message of a bot.

    Append a line that starts with "Instantiation date:" and has an ISO 8601 date
    (YYYY-MM-DD). If the system message is empty or not set, the line becomes the system
    message. If not, the line goes on a new line after the existing text. If the system
    message already has "Instantiation date:", the function does not change the bot.

    Args:
        bot: The bot to change. The function calls its set_system_message method to
            update the system message.
        today: The date to write in the line. The default is the current local date.
    """
    if INSTANTIATION_DATE_PREFIX in (bot.system_message or ""):
        return
    line = f"{INSTANTIATION_DATE_PREFIX} {(today or datetime.date.today()).isoformat()}"
    bot.set_system_message(f"{bot.system_message}\n{line}" if bot.system_message else line)


def make_bot_interruptible(bot: Bot) -> None:
    """Wrap a bot respond method to make it interruptible with Ctrl-C.
    This allows users to interrupt long-running bot operations (like API calls)
    by pressing Ctrl-C. The bot state remains consistent after interruption.
    Args:
        bot: The bot instance to make interruptible
    Note:
        This modifies the bot respond method in-place by wrapping it with
        interrupt handling logic. The original respond method is preserved
        and called from within the wrapper.
    """
    # Store the original respond method
    original_respond = bot.respond

    def interruptible_respond(prompt: str, role: str = "user") -> str:
        """Wrapped respond method that can be interrupted with Ctrl-C."""
        return run_interruptible(original_respond, prompt, role)

    # Replace the respond method with the interruptible version
    bot.respond = interruptible_respond


class BotSession:
    """
    Simple session interface for bot interactions.

    Provides a clean input(str) -> str interface that handles:
    - Command parsing and execution
    - Session state management
    - Bot lifecycle management
    - Conversation navigation
    - Backup/restore functionality

    Example:
        session = BotSession()
        response = session.input("Hello, how are you?")
        response = session.input("/help")
        response = session.input("/save mybot")
    """

    def __init__(
        self,
        bot_filename: Optional[str] = None,
        function_filter: Optional[Callable] = None,
        auto_initialize: bool = True,
    ):
        """
        Initialize a new bot session.

        Args:
            bot_filename: Optional path to a saved bot file to load
            function_filter: Optional filter for functional prompts
            auto_initialize: If True, creates a new bot automatically. If False,
                           bot must be created with /load or manually.
        """
        # Initialize context and configuration
        self.context = CLIContext()
        self.bot_filename = bot_filename
        self.function_filter = function_filter
        self.last_user_message = None
        self.pending_prefill = None
        self.last_command_response = ""
        self._chat_notices: List[str] = []

        # Initialize handlers
        self.system = SystemHandler()
        self.state = StateHandler()
        self.conversation = ConversationHandler()
        self.fp = DynamicFunctionalPromptHandler(function_filter=function_filter)
        self.prompts = PromptHandler()
        self.backup = BackupHandler()

        # Register commands
        self.commands = {
            "/help": self.system.help,
            "/clear": self.system.clear,
            "/verbose": self.system.verbose,
            "/quiet": self.system.quiet,
            "/config": self.system.config,
            "/auto_stash": self.system.auto_stash,
            "/load_stash": self.system.load_stash,
            "/save": self.state.save,
            "/load": self.state.load,
            "/up": self.conversation.up,
            "/down": self.conversation.down,
            "/left": self.conversation.left,
            "/right": self.conversation.right,
            "/root": self.conversation.root,
            "/lastfork": self.conversation.lastfork,
            "/nextfork": self.conversation.nextfork,
            "/label": self.conversation.label,
            "/leaf": self.conversation.leaf,
            "/combine_leaves": self.conversation.combine_leaves,
            "/auto": self.system.auto,
            "/fp": self.fp.execute,
            "/broadcast_fp": self.fp.broadcast_fp,
            "/p": self._handle_load_prompt,
            "/s": self._handle_save_prompt,
            "/add_tool": self.system.add_tool,
            "/models": self.system.models,
            "/switch": self.system.switch,
            "/d": self._handle_delete_prompt,
            "/r": self._handle_recent_prompts,
            "/backup": self.backup.backup,
            "/restore": self.backup.restore,
            "/backup_info": self.backup.backup_info,
            "/undo": self.backup.undo,
        }

        # Initialize metrics
        try:
            from bots.observability import metrics

            metrics.setup_metrics(verbose=False)
        except Exception as e:
            if self.context.config.verbose:
                print(f"Warning: metrics.setup_metrics failed: {e}")

        # Initialize bot if requested
        if auto_initialize:
            if bot_filename:
                # Try to load the specified bot file
                try:
                    result = self.state._load_bot_from_file(bot_filename, self.context)
                    if result["type"] == "error":
                        # If loading fails, create a new bot
                        self._initialize_new_bot()
                except Exception:
                    # If loading fails, create a new bot
                    self._initialize_new_bot()
            else:
                # No filename provided, create a new bot
                self._initialize_new_bot()

    def input(self, user_input: str) -> str:
        """
        Process user input and return response.

        Handles both commands (starting with /) and regular chat messages.

        Args:
            user_input: The user's input string

        Returns:
            String response from the bot or command execution
        """
        self.last_command_response = ""
        if not user_input or not user_input.strip():
            return ""

        user_input = user_input.strip()

        # Handle /exit specially - return a signal
        if user_input == "/exit":
            return "__EXIT__"

        # Special case: bare "clear" command (no slash) - delegate to SystemHandler
        if user_input.lower() == "clear":
            self.last_command_response = self._handle_command(self.context.bot_instance, "/clear")
            return self.last_command_response

        # Check if input contains a command at the end. Only a registered
        # command counts, so text like "see /usr/bin" is sent as plain chat.
        parts = user_input.split()
        has_command_at_end = len(parts) > 1 and parts[-1] in self.commands

        responses = []
        # Output the frontend must display itself. Chat replies are shown by the
        # real-time callbacks, so they are not included; chat errors, recovery
        # notices and auto-stash messages are (see _chat_notices).
        command_responses = []

        if has_command_at_end:
            # Extract message and command
            message = " ".join(parts[:-1])
            command = parts[-1]

            # First send the message as chat
            if self.context.bot_instance and message:
                chat_response = self._handle_chat(self.context.bot_instance, message)
                if chat_response:
                    responses.append(chat_response)
                command_responses.extend(self._chat_notices)

            # Then execute the command
            cmd_response = self._handle_command(self.context.bot_instance, command)
            if cmd_response:
                responses.append(cmd_response)
                command_responses.append(cmd_response)

        elif user_input.startswith("/"):
            # Command at start - handle normally
            cmd_response = self._handle_command(self.context.bot_instance, user_input)
            if cmd_response:
                responses.append(cmd_response)
                command_responses.append(cmd_response)

        else:
            # Regular chat
            if self.context.bot_instance:
                chat_response = self._handle_chat(self.context.bot_instance, user_input)
                if chat_response:
                    responses.append(chat_response)
                command_responses.extend(self._chat_notices)
            else:
                no_bot_msg = "No bot instance. Use /load to load a bot or create one manually."
                responses.append(no_bot_msg)
                command_responses.append(no_bot_msg)

        self.last_command_response = "\n\n".join(command_responses)
        return "\n\n".join(responses) if responses else ""

    def _handle_command(self, bot: Optional[Bot], user_input: str) -> str:
        """Handle command input and return string response."""
        parts = user_input.split()
        command = None
        args = []

        if parts[0].startswith("/"):
            command = parts[0]
            args = parts[1:]
        elif parts[-1].startswith("/"):
            command = parts[-1]
            args = parts[:-1]
        else:
            command = parts[0]
            args = parts[1:]

        # Commands that should trigger auto-backup (risky operations)
        risky_commands = {"/fp", "/broadcast_fp", "/combine_leaves", "/auto", "/load"}

        if command in self.commands:
            try:
                # Auto-backup before risky commands
                if self.context.config.auto_backup and command in risky_commands:
                    self.context.create_backup(f"before_{command[1:]}")

                result = self.commands[command](bot, self.context, args)

                if result:
                    # Handle dict returns from handlers
                    if isinstance(result, dict):
                        result_type = result.get("type", "system")
                        message = result.get("message", result.get("content", str(result)))
                        return f"[{result_type}] {message}"
                    else:
                        # String or other return type
                        return str(result)
                return ""

            except Exception as e:
                error_msg = f"Command error: {str(e)}"

                # Try backup restoration on error
                if self.context.config.auto_restore_on_error and self.context.has_backup():
                    restore_result = self.context.restore_backup()
                    return f"{error_msg}\n{restore_result}"
                elif self.context.conversation_backup and bot:
                    # Fallback to old conversation backup system
                    bot.tool_handler.clear()
                    bot.conversation = self.context.conversation_backup
                    return f"{error_msg}\nRestored conversation from backup"

                return error_msg
        else:
            return "Unrecognized command. Try /help."

    def _handle_chat(self, bot: Bot, user_input: str) -> str:
        """Handle chat input and return bot response.

        Text no real-time callback displays (auto-stash messages, a chat error and
        its recovery notice) is also left in self._chat_notices for the frontend.
        """
        self._chat_notices = []
        if not user_input:
            return ""

        try:
            # Track last user message for /s command
            self.last_user_message = user_input

            # Auto-backup before user message (if enabled)
            if self.context.config.auto_backup:
                self.context.create_backup("before_user_message")

            # Auto-stash if enabled
            stash_messages = []
            if self.context.config.auto_stash:
                stash_result = create_auto_stash()
                if "Auto-stash created:" in stash_result:
                    stash_messages.append(stash_result)
                elif "No changes to stash" not in stash_result:
                    stash_messages.append(stash_result)

            # Keep old conversation_backup for backward compatibility
            self.context.conversation_backup = bot.conversation

            # Get appropriate callback (respects verbose/quiet mode)
            callback = self.context.callbacks.get_standard_callback()

            # Execute the chat
            responses, _nodes = fp.chain(bot, [user_input], callback=callback)

            # Keep this bot's own metrics for the message (the display callback has
            # already shown them; /auto and backups read them from the context)
            latest = getattr(bot, "last_metrics", None)
            if isinstance(latest, dict):
                self.context.last_message_metrics = dict(latest)

            # Combine stash messages with bot response
            result_parts = []
            if stash_messages:
                result_parts.extend(stash_messages)
                self._chat_notices.extend(stash_messages)
            if responses and responses[0]:
                result_parts.append(responses[0])

            return "\n".join(result_parts) if result_parts else ""

        except Exception as e:
            error_msg = f"Chat error: {str(e)}"

            # Try backup restoration on error
            if self.context.config.auto_restore_on_error and self.context.has_backup():
                restore_result = self.context.restore_backup()
                result = f"{error_msg}\n{restore_result}"
            elif self.context.conversation_backup:
                # Fallback to old conversation backup system
                bot.tool_handler.clear()
                bot.conversation = self.context.conversation_backup
                result = f"{error_msg}\nRestored conversation from backup"
            else:
                result = error_msg
            self._chat_notices.append(result)
            return result

    def _handle_load_prompt(self, bot: Bot, context: CLIContext, args: List[str]) -> str:
        """Handle /p command to load prompts."""
        message, prefill_text = self.prompts.load_prompt(bot, context, args)
        if prefill_text:
            self.pending_prefill = prefill_text
        return message

    def _handle_save_prompt(self, bot: Bot, context: CLIContext, args: List[str]) -> str:
        """Handle /s command to save prompts."""
        return self.prompts.save_prompt(bot, context, args, self.last_user_message)

    def _handle_delete_prompt(self, bot: Bot, context: CLIContext, args: List[str]) -> str:
        """Handle /d command to delete prompts."""
        return self.prompts.delete_prompt(bot, context, args)

    def _handle_recent_prompts(self, bot: Bot, context: CLIContext, args: List[str]) -> str:
        """Handle /r command to show recent prompts."""
        message, prefill_text = self.prompts.recent_prompts(bot, context, args)
        if prefill_text:
            self.pending_prefill = prefill_text
        return message

    def _initialize_new_bot(self):
        """Initialize a new bot with default tools."""
        bot = AnthropicBot(
            model_engine=Engines.CLAUDE_SONNET_LATEST,
            max_tokens=self.context.config.max_tokens,
            temperature=self.context.config.temperature,
        )
        self.context.bot_instance = bot
        add_instantiation_date(bot)

        # Import and add tools
        from bots.tools.code_tools import view, view_dir
        from bots.tools.markdown_edit import markdown_edit, markdown_view
        from bots.tools.python_edit import python_edit, python_view
        from bots.tools.python_execution_tool import execute_python
        from bots.tools.self_tools import branch_self, remove_context
        from bots.tools.terminal_tools import execute_powershell, repair_mojibake
        from bots.tools.web_tool import web_search

        tools_to_add = [
            view,
            view_dir,
            python_view,
            markdown_view,
            execute_powershell,
            execute_python,
            branch_self,
            remove_context,
            web_search,
            python_edit,
            markdown_edit,
            repair_mojibake,
        ]

        bot.add_tools(*tools_to_add, lazy=False)

        # Add tool management tools with lazy loading
        # Register all tools but only load view_tools and load_tools
        from bots.tools.tool_management_tools import load_code, load_tools, view_tools

        bot.add_tools(load_code, lazy=True)
        bot.add_tools(view_tools, load_tools)

    @property
    def bot(self) -> Optional[Bot]:
        """Get the current bot instance."""
        return self.context.bot_instance

    def get_config(self) -> CLIConfig:
        """Get the current configuration."""
        return self.context.config

    def set_config(self, **kwargs):
        """Update configuration settings."""
        for key, value in kwargs.items():
            if hasattr(self.context.config, key):
                setattr(self.context.config, key, value)
