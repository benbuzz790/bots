"""
Example: Simple Logging Frontend

A minimal CLIFrontend that logs every interaction to a file and also echoes it
to the terminal. It shows how to write an alternative frontend.

The interactive CLI (``CLI.run()``) reads with ``input()`` and displays through
its own callbacks, so it does not route through ``context.frontend``. This
example therefore drives the conversation with its own small loop,
``run_logged_session``, which sends all input and output through the frontend.

Usage:
    from bots import AnthropicBot
    from examples.logging_frontend import LoggingFrontend, run_logged_session

    frontend = LoggingFrontend("session.log")
    run_logged_session(AnthropicBot(), frontend)
"""

import datetime
from typing import Any, Dict

from bots.dev.cli_frontend import CLIFrontend
from bots.foundation.base import Bot

EXIT_COMMANDS = {"/exit", "/quit"}


class LoggingFrontend(CLIFrontend):
    """Frontend that logs all interactions to a file."""

    def __init__(self, log_file: str = "cli_session.log"):
        super().__init__()
        self.log_file = log_file
        self._log("=" * 80)
        self._log(f"Session started: {datetime.datetime.now()}")
        self._log("=" * 80)

    def _log(self, message: str) -> None:
        """Write a message to the log file."""
        with open(self.log_file, "a", encoding="utf-8") as f:
            timestamp = datetime.datetime.now().strftime("%H:%M:%S")
            f.write(f"[{timestamp}] {message}\n")

    def display_message(self, role: str, content: str) -> None:
        """Log a conversation message."""
        self._log(f"{role.upper()}: {content}")
        print(f"{role}: {content}")

    def display_system(self, message: str) -> None:
        """Log a system message."""
        self._log(f"SYSTEM: {message}")
        print(f"System: {message}")

    def display_error(self, message: str) -> None:
        """Log an error message."""
        self._log(f"ERROR: {message}")
        print(f"Error: {message}")

    def display_metrics(self, metrics: Dict[str, Any]) -> None:
        """Log API usage metrics."""
        tokens = metrics.get("total_tokens", 0)
        duration = metrics.get("duration", 0.0)
        self._log(f"METRICS: {tokens} tokens, {duration:.2f}s")
        print(f"Metrics: {tokens} tokens, {duration:.2f}s")

    def display_tool_call(self, name: str, args: Dict[str, Any]) -> None:
        """Log a tool being called."""
        self._log(f"TOOL CALL: {name}")
        self._log(f"  Args: {args}")
        print(f"Tool: {name}({args})")

    def display_tool_result(self, name: str, result: str) -> None:
        """Log a tool result, truncated for readability."""
        truncated = result[:200] + "..." if len(result) > 200 else result
        self._log(f"TOOL RESULT: {name}")
        self._log(f"  Result: {truncated}")
        print(f"Result: {truncated}")

    def get_user_input(self, prompt: str = ">>> ") -> str:
        """Get input from the user and log it."""
        user_input = input(prompt)
        self._log(f"USER INPUT: {user_input}")
        return user_input

    def get_multiline_input(self, prompt: str) -> str:
        """Get multi-line input from the user and log it."""
        print(prompt)
        print("(Enter empty line to finish)")
        lines = []
        while True:
            line = input()
            if not line:
                break
            lines.append(line)
        content = "\n".join(lines)
        self._log(f"USER MULTILINE INPUT:\n{content}")
        return content

    def confirm(self, question: str) -> bool:
        """Ask for confirmation and log the answer."""
        response = input(f"{question} (y/n): ").lower().strip()
        confirmed = response in ["y", "yes"]
        self._log(f"CONFIRM: {question} -> {confirmed}")
        return confirmed


def _log_turn_tools(frontend: CLIFrontend, handler, previous_results: list) -> None:
    """Log the tool calls and results the current turn produced.

    Results are compared by identity with those present before the turn, so a turn
    that failed before running any tool doesn't replay the previous turn's tools.
    """
    previous_ids = {id(result) for result in previous_results}
    for request, result in zip(handler.get_requests(), handler.get_results()):
        if id(result) in previous_ids:
            continue
        name, args = handler.tool_name_and_input(request)
        frontend.display_tool_call(name or "?", args)
        frontend.display_tool_result(name or "?", str(result.get("content", result)))


def run_logged_session(bot: Bot, frontend: CLIFrontend) -> None:
    """Chat with ``bot`` until the user types /exit, routing all I/O through ``frontend``."""
    frontend.display_system("Type /exit to quit.")
    while True:
        try:
            user_input = frontend.get_user_input(">>> ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not user_input:
            continue
        if user_input.lower() in EXIT_COMMANDS:
            break
        handler = bot.tool_handler
        # Results left over from the previous turn; kept so they are not replayed.
        previous_results = list(handler.get_results())
        try:
            reply = bot.respond(user_input)
        except Exception as e:  # keep the session alive on API errors
            # respond() can fail after running tools (e.g. the autosave after them);
            # log what this turn ran before the error.
            _log_turn_tools(frontend, handler, previous_results)
            frontend.display_error(str(e))
            continue
        # respond() runs any tool calls itself; report them after the fact.
        _log_turn_tools(frontend, handler, previous_results)
        frontend.display_message("assistant", reply)
    frontend.display_system("Session ended.")


if __name__ == "__main__":
    from bots import AnthropicBot

    print("All interactions will be logged to 'example_session.log'")
    run_logged_session(AnthropicBot(), LoggingFrontend("example_session.log"))
