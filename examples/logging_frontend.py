"""
Example: Simple Logging Frontend
This is a minimal example frontend that logs all interactions to a file
instead of displaying them in the terminal. It demonstrates how to create
an alternative frontend implementation.
Usage:
    from bots.dev.cli import CLI
    from examples.logging_frontend import LoggingFrontend
    cli = CLI()
    cli.context.frontend = LoggingFrontend(cli.context, "session.log")
    cli.run()
"""

import datetime

from bots.dev.cli_frontend import CLIContext, CLIFrontend


class LoggingFrontend(CLIFrontend):
    """Frontend that logs all interactions to a file."""

    def __init__(self, context: CLIContext, log_file: str = "cli_session.log"):
        super().__init__(context)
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
        # Also print to terminal so user can see
        print(f"{role}: {content}")

    def display_system(self, message: str) -> None:
        """Log a system message."""
        self._log(f"SYSTEM: {message}")
        print(f"System: {message}")

    def display_error(self, message: str) -> None:
        """Log an error message."""
        self._log(f"ERROR: {message}")
        print(f"Error: {message}")

    def display_metrics(self, metrics: dict) -> None:
        """Log API usage metrics."""
        tokens = metrics.get("total_tokens", 0)
        duration = metrics.get("duration", 0.0)
        self._log(f"METRICS: {tokens} tokens, {duration:.2f}s")
        print(f"Metrics: {tokens} tokens, {duration:.2f}s")

    def display_tool_call(self, name: str, args: dict) -> None:
        """Log a tool being called."""
        self._log(f"TOOL CALL: {name}")
        self._log(f"  Args: {args}")
        print(f"Tool: {name}({args})")

    def display_tool_result(self, name: str, result: str) -> None:
        """Log a tool result."""
        # Truncate long results for readability
        truncated = result[:200] + "..." if len(result) > 200 else result
        self._log(f"TOOL RESULT: {name}")
        self._log(f"  Result: {truncated}")
        print(f"Result: {truncated}")

    def get_user_input(self, prompt: str = ">>> ") -> str:
        """Get input from user and log it."""
        user_input = input(prompt)
        self._log(f"USER INPUT: {user_input}")
        return user_input

    def get_multiline_input(self, prompt: str) -> str:
        """Get multi-line input from user and log it."""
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
        """Ask for confirmation and log response."""
        response = input(f"{question} (y/n): ").lower().strip()
        confirmed = response in ["y", "yes"]
        self._log(f"CONFIRM: {question} -> {confirmed}")
        return confirmed


# Example usage
if __name__ == "__main__":
    from bots.dev.cli import CLI

    print("Starting CLI with logging frontend...")
    print("All interactions will be logged to 'example_session.log'")
    print()
    cli = CLI()
    cli.context.frontend = LoggingFrontend(cli.context, "example_session.log")
    cli.run()
