import codecs
import glob
import logging
import os
import subprocess
import threading
import time
import traceback
import unicodedata
from datetime import datetime
from queue import Empty, Queue
from threading import Lock, Thread, local
from typing import Dict, Generator, List

from bots.dev.decorators import log_errors, toolify

logger = logging.getLogger(__name__)


class BOMRemover:
    """
    Utility class for removing BOMs from files automatically.
    Integrated into PowerShell execution pipeline.
    """

    TEXT_EXTENSIONS = {
        ".py",
        ".js",
        ".ts",
        ".jsx",
        ".tsx",
        ".html",
        ".htm",
        ".css",
        ".scss",
        ".sass",
        ".json",
        ".xml",
        ".yaml",
        ".yml",
        ".md",
        ".txt",
        ".csv",
        ".sql",
        ".sh",
        ".ps1",
        ".bat",
        ".cmd",
        ".ini",
        ".cfg",
        ".conf",
        ".log",
        ".gitignore",
        ".gitattributes",
        ".dockerignore",
        ".editorconfig",
        ".env",
        ".properties",
        ".toml",
        ".lock",
    }
    SKIP_DIRS = {
        ".git",
        ".svn",
        ".hg",
        "__pycache__",
        "node_modules",
        ".vscode",
        ".idea",
        ".pytest_cache",
        ".mypy_cache",
        "venv",
        ".venv",
        "env",
    }

    @staticmethod
    def should_process_file(file_path: str) -> bool:
        """
        Determine if a file should be processed for BOM removal.

        Args:
            file_path: Path to the file

        Returns:
            bool: True if file should be processed
        """
        if not os.path.isfile(file_path):
            return False
        if os.path.basename(file_path).startswith("."):
            return False
        _, ext = os.path.splitext(file_path.lower())
        return ext in BOMRemover.TEXT_EXTENSIONS

    @staticmethod
    def remove_bom_from_file(file_path: str) -> bool:
        """
        Remove BOM from a single file if present.

        Args:
            file_path: Path to the file

        Returns:
            bool: True if BOM was removed, False otherwise
        """
        try:
            if not BOMRemover.should_process_file(file_path):
                return False
            with open(file_path, "rb") as file:
                content = file.read()
            if content.startswith(codecs.BOM_UTF8):
                with open(file_path, "wb") as file:
                    file.write(content[len(codecs.BOM_UTF8) :])
                return True
        except Exception:
            return False

    @staticmethod
    def remove_bom_from_directory(directory: str, recursive: bool = True) -> int:
        """
        Remove BOMs from all eligible files in a directory.

        Args:
            directory: Directory path to process
            recursive: Whether to process subdirectories

        Returns:
            int: Number of files with BOMs removed
        """
        if not os.path.isdir(directory):
            return 0
        bom_count = 0
        try:
            if recursive:
                for root, dirs, files in os.walk(directory):
                    dirs[:] = [d for d in dirs if d not in BOMRemover.SKIP_DIRS]
                    for file in files:
                        file_path = os.path.join(root, file)
                        if BOMRemover.remove_bom_from_file(file_path):
                            bom_count += 1
            else:
                for file in os.listdir(directory):
                    file_path = os.path.join(directory, file)
                    if BOMRemover.remove_bom_from_file(file_path):
                        bom_count += 1
        except (FileNotFoundError, UnicodeDecodeError, OSError) as e:
            logger.error("Error removing BOMs from directory %s: %s", directory, str(e), exc_info=True)
            return bom_count
        except Exception:
            logger.exception("Unexpected error removing BOMs from directory %s", directory)
            raise
        return bom_count

    @staticmethod
    def remove_bom_from_pattern(pattern: str) -> int:
        """
        Remove BOMs from files matching a glob pattern.

        Args:
            pattern: Glob pattern to match files

        Returns:
            int: Number of files with BOMs removed
        """
        bom_count = 0
        try:
            for file_path in glob.glob(pattern, recursive=True):
                if BOMRemover.remove_bom_from_file(file_path):
                    bom_count += 1
        except (FileNotFoundError, UnicodeDecodeError, OSError) as e:
            logger.error("Error removing BOMs from pattern %s: %s", pattern, str(e), exc_info=True)
            return bom_count
        except Exception:
            logger.exception("Unexpected error removing BOMs from pattern %s", pattern)
            raise
        return bom_count


@log_errors
@toolify()
def execute_powershell(command: str, output_length_limit: str = "1000", timeout: str = "60") -> str:
    """
    Executes PowerShell commands in a stateful environment with automatic BOM removal

    Use when you need to run PowerShell commands and capture their output. If
    you have other tools available, you should use this as a fallback when the
    other tools fail. Coerces to utf-8 (no BOM).

    Potential use cases:
    - git commands
    - gh cli
    - other cli (which you may need to install using this tool)

    Parameters:
    - command (str): PowerShell command to execute.
    - output_length_limit (int, optional): Maximum number of lines in the output.
      If set, output exceeding this limit will be truncated. Default 200.

        Returns:
        str: The complete output from the command execution
    """
    manager = PowerShellManager.get_instance()
    output = "".join(manager.execute(command, int(output_length_limit), float(timeout)))
    return output


class PowerShellSession:
    """
    Manages a persistent PowerShell process for stateful command execution.
    Maintains a single PowerShell process that persists between commands,
    allowing for stateful operations like changing directories, setting
    environment variables, or activating virtual environments.

    Now includes automatic BOM removal after file operations.
    """

    def __init__(self, timeout: float = 300):
        self._process = None
        self._command_counter = 0
        self._output_queue = Queue()
        self._error_queue = Queue()
        self._reader_threads = []
        self._current_directory = os.getcwd()
        self._bom_remover = BOMRemover()
        self.startupinfo = None
        if os.name == "nt":
            self.startupinfo = subprocess.STARTUPINFO()
            self.startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW

    def _start_reader_threads(self):
        """Start background threads to read stdout and stderr"""

        def reader_thread(pipe, queue):
            try:
                for line in pipe:
                    # Decode bytes as UTF-8 (PowerShell outputs UTF-8 after chcp 65001)
                    # This fixes mojibake issues with special characters like ✓ and ✗ (Issue #208)
                    decoded_line = line.decode("utf-8", errors="replace").rstrip("\n\r")
                    queue.put(decoded_line)
            finally:
                queue.put(None)

        self._reader_threads = [
            Thread(target=reader_thread, args=(self._process.stdout, self._output_queue), daemon=True),
            Thread(target=reader_thread, args=(self._process.stderr, self._error_queue), daemon=True),
        ]
        for thread in self._reader_threads:
            thread.start()

    def __enter__(self):
        if not self._process:
            self._process = subprocess.Popen(
                ["powershell", "-NoProfile", "-NoLogo", "-NonInteractive", "-Command", "-"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                startupinfo=self.startupinfo,
                encoding=None,  # Read as bytes to handle encoding properly
                errors=None,
                bufsize=0,  # Unbuffered for binary mode
            )
            self._start_reader_threads()
            init_commands = [
                "chcp 65001 > $null",  # Set console to UTF-8 code page (fixes mojibake - Issue #186)
                "$VerbosePreference='SilentlyContinue'",
                "$DebugPreference='SilentlyContinue'",
                "$ProgressPreference='SilentlyContinue'",
                "$WarningPreference='SilentlyContinue'",
                "$ErrorActionPreference='Stop'",
                "function prompt { '' }",
                # 'utf8NoBOM' only exists in PowerShell 6+; Windows PowerShell 5.1 rejects it, so there use
                # 'utf8' (writes a BOM, which _post_execution_bom_cleanup strips afterwards)
                "if ($PSVersionTable.PSVersion.Major -ge 6) { $PSDefaultParameterValues['*:Encoding']='utf8NoBOM' } "
                "else { $PSDefaultParameterValues['*:Encoding']='utf8' }",
                "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8",
                "[Console]::InputEncoding=[System.Text.Encoding]::UTF8",
                "$OutputEncoding=[System.Text.Encoding]::UTF8",
                "$env:PYTHONIOENCODING='utf-8'",
                """
        function Invoke-SafeCommand {
            param([string]$Command)
            try {
                Invoke-Expression $Command
                return $true
            } catch {
                Write-Error $_
                return $false
            }
        }
                        """.strip(),
                """
        # Detect Windows platform reliably across PowerShell versions
        $isWindows = $false
        if ($PSVersionTable.PSVersion.Major -ge 6) {
            # PowerShell Core - use built-in $IsWindows variable
            $isWindows = $IsWindows
        } else {
            # Windows PowerShell - check environment variable
            $isWindows = $env:OS -eq 'Windows_NT'
        }

        if ($isWindows) {
            # Windows-specific: Use Recycle Bin
            Add-Type -AssemblyName Microsoft.VisualBasic
            function Remove-ItemSafely {
                param(
                    [Parameter(Mandatory=$true, ValueFromPipeline=$true, Position=0)]
                    [string[]]$Path,
                    [switch]$Recurse,
                    [switch]$Force
                )
                process {
                    foreach ($item in $Path) {
                        $fullPath = $null
                        try {
                            $fullPath = Resolve-Path $item -ErrorAction Stop
                        } catch {
                            Write-Error "Cannot find path '$item' because it does not exist."
                            continue
                        }

                        if (Test-Path $fullPath -PathType Container) {
                            [Microsoft.VisualBasic.FileIO.FileSystem]::DeleteDirectory(
                                $fullPath,
                                'OnlyErrorDialogs',
                                'SendToRecycleBin'
                            )
                        } else {
                            [Microsoft.VisualBasic.FileIO.FileSystem]::DeleteFile(
                                $fullPath,
                                'OnlyErrorDialogs',
                                'SendToRecycleBin'
                            )
                        }
                    }
                }
            }
        } else {
            # Non-Windows: Use standard Remove-Item
            function Remove-ItemSafely {
                param(
                    [Parameter(Mandatory=$true, ValueFromPipeline=$true, Position=0)]
                    [string[]]$Path,
                    [switch]$Recurse,
                    [switch]$Force
                )
                process {
                    foreach ($item in $Path) {
                        $params = @{Path = $item}
                        if ($Recurse) { $params.Recurse = $true }
                        if ($Force) { $params.Force = $true }
                        Remove-Item @params
                    }
                }
            }
        }

        # Set aliases on all platforms
        Set-Alias -Name rm -Value Remove-ItemSafely -Option AllScope
        Set-Alias -Name del -Value Remove-ItemSafely -Option AllScope
                        """.strip(),
            ]
            for cmd in init_commands:
                self._process.stdin.write((cmd + "\n").encode("utf-8"))
            self._process.stdin.flush()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self._process:
            try:
                self._process.terminate()
                self._process.wait(timeout=5)
            except Exception:
                self._process.kill()
            finally:
                self._process = None
                self._output_queue = Queue()
                self._error_queue = Queue()
                self._reader_threads = []

    def _detect_file_operations(self, code: str) -> List[str]:
        """
        Detect file operations in PowerShell code that might create files with BOMs.

        Args:
            code: PowerShell code to analyze

        Returns:
            List of detected file operations/patterns
        """
        file_operations = []
        write_cmdlets = [
            "Out-File",
            "Set-Content",
            "Add-Content",
            "Export-Csv",
            "Export-Clixml",
            "Export-Json",
            "Tee-Object",
            "Start-Transcript",
            "ConvertTo-Json",
            "ConvertTo-Csv",
            "ConvertTo-Html",
            "ConvertTo-Xml",
        ]
        redirection_patterns = [">", ">>", "|", "Tee"]
        code_lower = code.lower()
        for cmdlet in write_cmdlets:
            if cmdlet.lower() in code_lower:
                file_operations.append(f"file_write:{cmdlet}")
        for pattern in redirection_patterns:
            if pattern in code:
                file_operations.append(f"redirection:{pattern}")
        if any((pattern in code_lower for pattern in ["new-item", "copy-item", "move-item"])):
            file_operations.append("file_manipulation")
        return file_operations

    def _post_execution_bom_cleanup(self, code: str, current_dir: str) -> int:
        """
        Perform BOM cleanup after command execution based on what the command did.

        Args:
            code: The executed PowerShell code
            current_dir: Current working directory

        Returns:
            int: Number of files cleaned
        """
        file_operations = self._detect_file_operations(code)
        if not file_operations:
            return 0  # bom_count = 0
        bom_count = 0
        try:
            bom_count += self._bom_remover.remove_bom_from_directory(current_dir, recursive=False)
            if any(("Export-" in op for op in file_operations)):
                bom_count += self._bom_remover.remove_bom_from_pattern(os.path.join(current_dir, "*.csv"))
                bom_count += self._bom_remover.remove_bom_from_pattern(os.path.join(current_dir, "*.json"))
                bom_count += self._bom_remover.remove_bom_from_pattern(os.path.join(current_dir, "*.xml"))
            if any(("redirection" in op for op in file_operations)):
                bom_count += self._bom_remover.remove_bom_from_pattern(os.path.join(current_dir, "*.txt"))
                bom_count += self._bom_remover.remove_bom_from_pattern(os.path.join(current_dir, "*.log"))
        except Exception:
            pass
        return bom_count

    def execute(self, code: str, timeout: float = 60) -> str:
        """
        Execute PowerShell code and return its complete output.
        Includes automatic BOM removal after file operations.

        Args:
            code: The PowerShell code to execute
            timeout: Maximum time in seconds to wait for command completion

        Returns:
            The complete output from the command(s)

        Raises:
            Exception if the process is not running or other execution errors
            TimeoutError if command execution exceeds timeout (includes partial output with timestamps)
        """
        if not self._process:
            raise Exception("PowerShell process is not running")
        try:
            self._command_counter += 1
            delimiter = f"<<<COMMAND_{self._command_counter}_COMPLETE>>>"
            wrapped_code = self._wrap_code_safely(code, delimiter)
            while not self._output_queue.empty():
                self._output_queue.get_nowait()
            while not self._error_queue.empty():
                self._error_queue.get_nowait()
            self._process.stdin.write((wrapped_code + "\n").encode("utf-8"))
            self._process.stdin.flush()
            output_lines = []
            error_output = []
            start_time = time.time()
            done = False

            # Track timestamps for each line
            timestamped_output = []
            timestamped_errors = []

            while not done:
                current_time = time.time()
                elapsed = current_time - start_time

                if elapsed > timeout:
                    # Timeout occurred - format output with timestamps
                    timeout_msg = f"\n{'='*60}\nTIMEOUT after {timeout} seconds\n{'='*60}\n"
                    timeout_msg += f"Command started at: {datetime.fromtimestamp(start_time).strftime('%H:%M:%S.%f')[:-3]}\n"
                    timeout_msg += (
                        f"Timeout occurred at: {datetime.fromtimestamp(current_time).strftime('%H:%M:%S.%f')[:-3]}\n"
                    )
                    timeout_msg += f"\nPartial output collected ({len(timestamped_output)} lines):\n"
                    timeout_msg += "-" * 60 + "\n"

                    for timestamp, line in timestamped_output:
                        timeout_msg += f"[{timestamp}] {line}\n"

                    if timestamped_errors:
                        timeout_msg += "\n" + "-" * 60 + "\n"
                        timeout_msg += f"Errors collected ({len(timestamped_errors)} lines):\n"
                        timeout_msg += "-" * 60 + "\n"
                        for timestamp, line in timestamped_errors:
                            timeout_msg += f"[{timestamp}] {line}\n"

                    timeout_msg += "=" * 60 + "\n"
                    raise TimeoutError(timeout_msg)

                if self._process.poll() is not None:
                    raise Exception("PowerShell process unexpectedly closed")
                try:
                    line = self._output_queue.get(timeout=0.1)
                    if line is None:
                        raise Exception("PowerShell process closed stdout")
                    if line == delimiter:
                        done = True
                    else:
                        output_lines.append(line)
                        # Add timestamp for this line
                        line_time = datetime.fromtimestamp(time.time()).strftime("%H:%M:%S.%f")[:-3]
                        timestamped_output.append((line_time, line))
                except Empty:
                    pass
                try:
                    while True:
                        line = self._error_queue.get_nowait()
                        if line is None:
                            raise Exception("PowerShell process closed stderr")
                        error_output.append(line)
                        # Add timestamp for error line
                        line_time = datetime.fromtimestamp(time.time()).strftime("%H:%M:%S.%f")[:-3]
                        timestamped_errors.append((line_time, line))
                except Empty:
                    pass
            all_output = [line for line in output_lines if line.strip()]
            if error_output:
                error_lines = [line for line in error_output if line.strip()]
                if error_lines:
                    all_output.extend(["", "Errors:", *error_lines])
            try:
                current_dir = self._get_current_directory()
                truncated_code = code[:30] + "..." if len(code) > 30 else code
                dir_info = f"{current_dir}> {truncated_code}"
                bom_count = self._post_execution_bom_cleanup(code, current_dir)
                if bom_count > 0:
                    dir_info += f" [BOM cleanup: {bom_count} files processed]"
                if all_output:
                    all_output.insert(0, dir_info)
                else:
                    all_output = [dir_info]
            except Exception:
                pass  # If we can't get directory, continue without it
            return "\n".join(all_output)
        except Exception as e:
            self.__exit__(type(e), e, e.__traceback__)
            raise

    def _get_current_directory(self) -> str:
        """Get the current directory from the PowerShell session."""
        if not self._process:
            return "unknown"
        try:
            temp_counter = self._command_counter + 1000  # Use different counter to avoid conflicts
            delimiter = f"<<<DIR_QUERY_{temp_counter}_COMPLETE>>>"
            while not self._output_queue.empty():
                try:
                    self._output_queue.get_nowait()
                except Exception:
                    break
            dir_command = f"(Get-Location).Path; Write-Output '{delimiter}'"
            self._process.stdin.write((dir_command + "\n").encode("utf-8"))
            self._process.stdin.flush()
            start_time = time.time()
            result_lines = []
            while time.time() - start_time < 2:  # 2 second timeout
                try:
                    line = self._output_queue.get(timeout=0.1)
                    if line == delimiter:
                        break
                    elif line and line.strip():
                        result_lines.append(line.strip())
                except Exception:
                    continue
            for line in result_lines:
                if line and (not line.startswith("PS ")) and (":\\" in line or line.startswith("/")):
                    self._current_directory = line
                    return line
            return self._current_directory
        except Exception:
            return self._current_directory

    def _wrap_code_safely(self, code: str, delimiter: str) -> str:
        """
        Safely wrap code for execution, handling complex strings and
        multiline code.
        """
        return f"""$ErrorActionPreference = 'Stop'

# Execute in main scope
{code}

# Collect output after execution
# Send completion delimiter
Write-Output '{delimiter}'"""


class PowerShellManager:
    """
    Thread-safe PowerShell session manager that maintains separate
    sessions.
    Each instance automatically gets its own unique ID and isolated PowerShell session.
    Includes session recovery logic for lost or failed sessions.
    Now includes integrated BOM removal capabilities.
    """

    _instances: Dict[str, "PowerShellManager"] = {}
    _lock = Lock()

    @classmethod
    def get_instance(cls, bot_id: str = None) -> "PowerShellManager":
        """
        Get or create a PowerShell manager instance for the given bot_id.
        If no bot_id is provided, uses the current thread name.

        Args:
            bot_id: Optional identifier for the bot instance

        Returns:
            The PowerShell manager instance for this bot/thread
        """
        if bot_id is None:
            bot_id = threading.current_thread().name
        with cls._lock:
            if bot_id not in cls._instances:
                instance = cls.__new__(cls)
                instance.bot_id = bot_id
                instance._thread_local = local()
                instance.created_at = datetime.now()
                cls._instances[bot_id] = instance
            return cls._instances[bot_id]

    def __init__(self):
        """
        Private initializer - use get_instance() instead.
        """
        raise RuntimeError("Use PowerShellManager.get_instance() to create or get a PowerShell manager")

    @property
    def session(self) -> PowerShellSession:
        """
        Get the PowerShell session for the current thread.
        Creates a new session if none exists or if the current session is
        invalid.
        """
        try:
            if not hasattr(self._thread_local, "session"):
                self._start_new_session()
            elif not self._is_session_valid():
                self.cleanup()
                self._start_new_session()
            return self._thread_local.session
        except Exception:
            self._start_new_session()
            return self._thread_local.session

    def _start_new_session(self):
        """
        Starts a new PowerShell session for the current thread.
        """
        self._thread_local.session = PowerShellSession()
        self._thread_local.session.__enter__()

    def _is_session_valid(self) -> bool:
        """
        Checks if the current session is valid and responsive.
        Returns:
            bool: True if session is valid, False otherwise
        """
        try:
            if not hasattr(self._thread_local, "session"):
                return False
            session = self._thread_local.session
            if not session._process or session._process.poll() is not None:
                return False
            test_output = session.execute("Write-Output 'test'", timeout=5)
            return "test" in test_output
        except Exception as e:
            print(f"Session validation failed: {str(e)}")
            return False

    def execute(self, code: str, output_length_limit: str = "60", timeout: float = 60) -> Generator[str, None, None]:
        """
        Execute PowerShell code in the session with automatic recovery and BOM removal.

        Args:
            code: PowerShell code to execute
            output_length_limit: Maximum number of lines in output
            timeout: Maximum time in seconds to wait for command completion

        Yields:
            Command output as strings
        """
        max_retries = 0
        retry_count = 0

        def _process_error(error):
            error_message = f"Tool Failed: {str(error)}\n"
            error_message += f"Traceback:\n{''.join(traceback.format_tb(error.__traceback__))}"
            return error_message

        while retry_count <= max_retries:
            try:
                processed_code = _process_commands(code)
                output = self.session.execute(processed_code, timeout)
                if output_length_limit is not None and output:
                    output_length_limit_int = int(output_length_limit)
                    lines = output.splitlines()
                    if len(lines) > output_length_limit_int:
                        half_limit = output_length_limit_int // 2
                        start_lines = lines[:half_limit]
                        end_lines = lines[-half_limit:]
                        lines_omitted = len(lines) - output_length_limit_int
                        truncated_output = "\n".join(start_lines)
                        truncated_output += f"\n\n... {lines_omitted} lines omitted ...\n\n"
                        truncated_output += "\n".join(end_lines)
                        output_file = os.path.join(os.getcwd(), f"ps_output_{self.bot_id}.txt")
                        with open(output_file, "w", encoding="utf-8", errors="replace", newline="") as f:
                            f.write(output)
                        BOMRemover.remove_bom_from_file(output_file)
                        truncated_output += f"\nFull output saved to {output_file}"
                        yield truncated_output
                    else:
                        yield output
                else:
                    yield output
                break
            except Exception as e:
                retry_count += 1
                if retry_count <= max_retries:
                    print('f"Command failed, attempt {retry_count} of {max_retries}. "f"Starting new session..."')
                    self.cleanup()
                else:
                    yield _process_error(e)

    def cleanup(self):
        """
        Clean up the PowerShell session for the current thread.
        Should be called when work is done or when a session needs to be reset.
        """
        if hasattr(self._thread_local, "session"):
            try:
                self._thread_local.session.__exit__(None, None, None)
            except Exception as e:
                print(f"Error during session cleanup: {str(e)}")
            finally:
                delattr(self._thread_local, "session")


def _get_active_sessions() -> list:
    """
    Get information about all active PowerShell sessions.

        Returns:
        List of dictionaries containing session information
    """
    sessions = []
    for thread in threading.enumerate():
        if hasattr(thread, "_thread_local"):
            local_dict = thread._thread_local.__dict__
            if "ps_manager" in local_dict:
                manager = local_dict["ps_manager"]
                sessions.append(
                    {
                        "bot_id": manager.bot_id,
                        "thread_name": thread.name,
                        "created_at": manager.created_at.isoformat(),
                        "active": hasattr(manager._thread_local, "session"),
                    }
                )
    return sessions


def _process_commands(code: str) -> str:
    """
    Process PowerShell commands separated by &&, ensuring each command only
    runs if the previous succeeded.
    Uses PowerShell error handling to catch both command failures and
    non-existent commands.

    Enhanced to better handle complex multiline code blocks.

        Args:
        code (str): The original command string with && separators

        Returns:
        str: PowerShell code with proper error checking between commands
    """
    if "\n" in code.strip() and "&&" not in code:
        return code
    commands = []
    current_cmd = ""
    i = 0
    in_quotes = False
    quote_char = None
    while i < len(code):
        char = code[i]
        if char in ['"', "'"] and (i == 0 or code[i - 1] != "\\"):
            if not in_quotes:
                in_quotes = True
                quote_char = char
            elif char == quote_char:
                in_quotes = False
                quote_char = None
        if not in_quotes and i < len(code) - 1 and (code[i : i + 2] == "&&"):
            commands.append(current_cmd.strip())
            current_cmd = ""
            i += 2
            continue
        current_cmd += char
        i += 1
    if current_cmd.strip():
        commands.append(current_cmd.strip())
    if len(commands) <= 1:
        return code
    processed_commands = []
    for cmd in commands:
        wrapped_cmd = (
            f'$ErrorActionPreference = "Stop"; try {{ {cmd}; $LastSuccess = $true }} catch {{ $LastSuccess = $false; $_ }}'
        )
        processed_commands.append(wrapped_cmd)
    return "; ".join([processed_commands[0]] + [f"if ($LastSuccess) {{ {cmd} }}" for cmd in processed_commands[1:]])


def _remove_bom_from_current_directory(recursive: bool = True) -> str:
    """
    Manually remove BOMs from all eligible files in the current directory.

        Args:
        recursive: Whether to process subdirectories

        Returns:
        str: Summary of BOM removal operation
    """
    current_dir = os.getcwd()
    bom_count = BOMRemover.remove_bom_from_directory(current_dir, recursive)
    if bom_count > 0:
        return f"BOM removal completed. {bom_count} files processed in {current_dir}"
    else:
        return f"No BOMs found in {current_dir}"


@toolify()
def remove_bom_from_files(file_pattern: str) -> str:
    """
    Manually remove BOMs from files matching a specific pattern.

        Args:
        file_pattern: Glob pattern to match files (e.g., "*.py", "**/*.txt")

        Returns:
        str: Summary of BOM removal operation
    """
    bom_count = BOMRemover.remove_bom_from_pattern(file_pattern)
    if bom_count > 0:
        return f"BOM removal completed. {bom_count} files processed matching pattern: {file_pattern}"
    else:
        return f"No BOMs found in files matching pattern: {file_pattern}"


@toolify()
def check_files_for_bom(directory: str = None) -> str:
    """
    Check files for BOMs without removing them.

        Args:
        directory: Directory to check (defaults to current directory)

        Returns:
        str: Report of files containing BOMs
    """
    if directory is None:
        directory = os.getcwd()
    bom_files = []
    try:
        for root, dirs, files in os.walk(directory):
            dirs[:] = [d for d in dirs if d not in BOMRemover.SKIP_DIRS]
            for file in files:
                file_path = os.path.join(root, file)
                if not BOMRemover.should_process_file(file_path):
                    continue
                try:
                    with open(file_path, "rb") as f:
                        content = f.read(3)  # Only read first 3 bytes
                    if content.startswith(codecs.BOM_UTF8):
                        bom_files.append(file_path)
                except Exception as e:
                    print(f"Error checking {file_path}: {str(e)}")
    except Exception as e:
        return f"Error scanning directory {directory}: {str(e)}"
    if bom_files:
        file_list = "\n".join((f"  - {f}" for f in bom_files))
        return f"Found {len(bom_files)} files with BOMs in {directory}:\n{file_list}"
    else:
        return f"No BOMs found in {directory}"


def _generate_mojibake_map():
    """
    Generate a mapping of mojibake patterns to correct UTF-8 characters.

    Mojibake occurs when UTF-8 bytes are misinterpreted as Windows-1252 (or similar).
    This function creates a lookup table for common mojibake patterns.

        Returns:
        dict: Mapping from mojibake strings to correct characters
    """
    common_chars = [
        # Arrows
        "→",
        "←",
        "↑",
        "↓",
        "↔",
        "↕",
        # Dashes
        "—",
        "–",
        # Quotes (using Unicode escapes to prevent this file from being "fixed" by itself)
        "\u201c",  # left double quote "
        "\u201d",  # right double quote "
        "\u201e",  # double low-9 quote „
        "\u2018",  # left single quote '
        "\u2019",  # right single quote '
        "\u201a",  # single low-9 quote ‚
        # Punctuation
        "…",
        "•",
        "·",
        "‧",
        # Math
        "×",
        "÷",
        "±",
        "≠",
        "≤",
        "≥",
        "≈",
        # Currency
        "€",
        "£",
        "¥",
        # Accented characters
        "é",
        "è",
        "ê",
        "ë",
        "à",
        "â",
        "ä",
        "ô",
        "ö",
        "ù",
        "û",
        "ü",
        "ç",
        "ñ",
        # Symbols
        "©",
        "®",
        "™",
        "°",
        "§",
        "¶",
    ]

    mojibake_map = {}
    for char in common_chars:
        try:
            # UTF-8 bytes interpreted as Windows-1252 (latin-1)
            # We use latin-1 instead of windows-1252 because it's more permissive
            # and handles all byte values 0x00-0xFF
            mojibake = char.encode("utf-8").decode("latin-1")
            # Skip identity mappings (single-byte characters that don't change)
            if mojibake != char:
                mojibake_map[mojibake] = char
        except (UnicodeDecodeError, UnicodeEncodeError):
            pass

    return mojibake_map


def _generate_byte_mojibake_map():
    """
    Generate a mapping of byte-level mojibake patterns to correct UTF-8 bytes.

    This handles cases where mojibake is already stored as UTF-8 in the file,
    but represents double-encoded characters.

        Returns:
        dict: Mapping from mojibake bytes to correct UTF-8 bytes
    """
    byte_map = {}

    # Common mojibake patterns at byte level
    # These are UTF-8 bytes that represent mojibake when decoded as UTF-8
    common_patterns = {
        # Em dash — (U+2014)
        # Correct: \xe2\x80\x94
        # Mojibake: \xc3\xa2\xe2\x82\xac\xe2\x80\x9d (â€")
        b"\xc3\xa2\xe2\x82\xac\xe2\x80\x9d": b"\xe2\x80\x94",
        # En dash – (U+2013)
        # Mojibake: \xc3\xa2\xe2\x82\xac\xe2\x80\x9c (â€")
        b"\xc3\xa2\xe2\x82\xac\xe2\x80\x9c": b"\xe2\x80\x93",
        # Left double quote " (U+201C)
        # Mojibake: \xc3\xa2\xe2\x82\xac\xc5\x93 (â€œ)
        b"\xc3\xa2\xe2\x82\xac\xc5\x93": b"\xe2\x80\x9c",
        # Right double quote " (U+201D)
        # Mojibake: \xc3\xa2\xe2\x82\xac\xc2\x9d (â€)
        b"\xc3\xa2\xe2\x82\xac\xc2\x9d": b"\xe2\x80\x9d",
        # Left single quote ' (U+2018)
        # Mojibake: \xc3\xa2\xe2\x82\xac\xcb\x9c (â€˜)
        b"\xc3\xa2\xe2\x82\xac\xcb\x9c": b"\xe2\x80\x98",
        # Right single quote ' (U+2019)
        # Mojibake: \xc3\xa2\xe2\x82\xac\xe2\x84\xa2 (â€™)
        b"\xc3\xa2\xe2\x82\xac\xe2\x84\xa2": b"\xe2\x80\x99",
        # Ellipsis … (U+2026)
        # Mojibake: \xc3\xa2\xe2\x82\xac\xc2\xa6 (â€¦)
        b"\xc3\xa2\xe2\x82\xac\xc2\xa6": b"\xe2\x80\xa6",
        # Bullet • (U+2022)
        # Mojibake: \xc3\xa2\xe2\x82\xac\xc2\xa2 (â€¢)
        b"\xc3\xa2\xe2\x82\xac\xc2\xa2": b"\xe2\x80\xa2",
    }

    byte_map.update(common_patterns)
    return byte_map


def _repair_mojibake_in_text(text: str, mojibake_map: dict = None) -> tuple:
    """
    Repair mojibake characters in text.

        Args:
        text: Text potentially containing mojibake
        mojibake_map: Optional pre-generated mojibake mapping

        Returns:
        tuple: (repaired_text, replacement_count, replacements_made)
    """
    if mojibake_map is None:
        mojibake_map = _generate_mojibake_map()

    repaired = text
    replacement_count = 0
    replacements_made = {}

    # Sort by length (longest first) to handle overlapping patterns
    for mojibake, correct in sorted(mojibake_map.items(), key=lambda x: len(x[0]), reverse=True):
        if mojibake in repaired:
            count = repaired.count(mojibake)
            repaired = repaired.replace(mojibake, correct)
            replacement_count += count
            replacements_made[mojibake] = (correct, count)

    return repaired, replacement_count, replacements_made


def _build_mojibake_byte_lookup():
    """
    Map each character that a single byte can become under cp1252 or latin-1
    back to that byte, for the bytes 0x80-0xFF only.

    cp1252 leaves 0x81, 0x8D, 0x8F, 0x90 and 0x9D undefined; decoders that
    meet them (and latin-1) produce the C1 control of the same value, so both
    the cp1252 character and the C1 control map back to the byte.
    """
    lookup = {}
    for value in range(0x80, 0x100):
        lookup[chr(value)] = value
        try:
            lookup[bytes([value]).decode("cp1252")] = value
        except UnicodeDecodeError:
            pass
    return lookup


_MOJIBAKE_BYTE_LOOKUP = _build_mojibake_byte_lookup()


def _plausible_repair(decoded: str, aggressive: bool = False, two_byte: bool = True) -> bool:
    """
    Reject repairs that produce unlikely characters, to protect valid text.

    Three- and four-byte sequences rarely occur by chance and are accepted.
    A two-byte sequence is just two Latin-1 characters, which valid text can
    contain (e.g. "«Ä»" holds Ä» = C4 BB = U+013B). By default only two-byte
    sequences that decode into Latin-1 (U+00A0-U+00FF, mojibake starting with
    Â or Ã) are accepted; the rest (Latin Extended, Greek, Cyrillic, Hebrew,
    Arabic) need aggressive=True. With two_byte=False no two-byte sequence is
    accepted: even Latin-1 results are ambiguous ("«Ã»" is valid text but also
    mojibake for "«û"), so unattended callers such as the pre-commit hook leave
    them alone.
    """
    codepoint = ord(decoded)
    if unicodedata.category(decoded) in ("Cc", "Cs", "Cn", "Co"):
        return False
    if codepoint < 0x800:
        if not two_byte:
            return False
        if aggressive:
            # Still reject scripts past Arabic (e.g. a sharp s followed by a
            # guillemet decodes to N'Ko).
            return codepoint <= 0x6FF
        return codepoint <= 0xFF
    return True


def _repair_mojibake_pass(text: str, aggressive: bool = False, two_byte: bool = True) -> tuple:
    """One pass of the general repair. Returns (text, count, replacements)."""
    lookup = _MOJIBAKE_BYTE_LOOKUP
    out = []
    count = 0
    replacements = {}
    i = 0
    length = len(text)
    while i < length:
        lead = lookup.get(text[i])
        if lead is None or lead < 0xC2 or lead > 0xF4:
            out.append(text[i])
            i += 1
            continue
        size = 2 if lead < 0xE0 else 3 if lead < 0xF0 else 4
        chunk = text[i : i + size]
        raw = [lookup.get(ch) for ch in chunk]
        if len(chunk) == size and all(b is not None and 0x80 <= b <= 0xBF for b in raw[1:]):
            try:
                decoded = bytes(raw).decode("utf-8")
            except UnicodeDecodeError:
                decoded = None
            if decoded is not None and _plausible_repair(decoded, aggressive, two_byte):
                out.append(decoded)
                count += 1
                previous = replacements.get(chunk, (decoded, 0))[1]
                replacements[chunk] = (decoded, previous + 1)
                i += size
                continue
        out.append(text[i])
        i += 1
    return "".join(out), count, replacements


def _repair_mojibake_general(text: str, max_passes: int = 3, aggressive: bool = False, two_byte: bool = True) -> tuple:
    """
    Repair UTF-8 text that was mis-decoded as cp1252 or latin-1.

    Each run of characters that maps back to one complete, valid UTF-8
    multi-byte sequence is replaced by the character it encodes. Runs that do
    not form valid UTF-8, or that decode to an implausible character, are left
    alone, so valid accented, CJK and emoji text is not changed. Two-byte runs
    that decode outside Latin-1 are ambiguous and are repaired only when
    aggressive is True, and no two-byte run is repaired when two_byte is False.
    Passes repeat to undo mojibake that was encoded more
    than once.

        Returns:
        tuple: (repaired_text, replacement_count, replacements_made)
    """
    total = 0
    replacements = {}
    for _ in range(max_passes):
        text, count, made = _repair_mojibake_pass(text, aggressive, two_byte)
        if count == 0:
            break
        total += count
        for chunk, (correct, n) in made.items():
            previous = replacements.get(chunk, (correct, 0))[1]
            replacements[chunk] = (correct, previous + n)
    return text, total, replacements


@toolify()
def repair_mojibake(file_path: str, backup: str = "true", aggressive: str = "false", two_byte: str = "true") -> str:
    """
    Repair mojibake (corrupted UTF-8) characters in a text file.

    Mojibake occurs when UTF-8 encoded text is incorrectly interpreted as
    Windows-1252 or another encoding. Common examples:
    - → becomes Ã¢â€ â€™
    - " becomes â€œ
    - é becomes Ã©

    This tool detects and repairs these corrupted characters. Any run of
    characters that maps back to a valid UTF-8 multi-byte sequence is decoded,
    repeatedly if the text was mis-decoded more than once. Valid accented,
    CJK and emoji text is left unchanged.

    A two-character run such as "Ä»" is ambiguous: it may be mojibake for a
    letter like "Ļ", or valid text (a quoted "«Ä»"). By default only two-byte
    runs that decode to a Latin-1 character (U+00A0-U+00FF, such as "Ã©" to
    "é" or "Â³" to "³") are repaired. Pass aggressive="true" to also repair
    two-byte runs that decode to Latin Extended, Greek, Cyrillic, Hebrew or
    Arabic letters; use it only on files known to hold such mojibake.
    Even Latin-1 results can be wrong ("«Ã»" is valid text but also reads as
    mojibake for "«û"), so unattended callers pass two_byte="false" to repair
    only three- and four-byte sequences, which rarely occur by chance.

        Args:
        file_path: Path to the file to repair
        backup: Whether to create a .bak backup file (default: "true")
        aggressive: Whether to repair ambiguous two-byte runs (default: "false")
        two_byte: Whether to repair two-byte runs at all (default: "true")

        Returns:
        str: Summary of repairs made

    Example:
        repair_mojibake("document.md")
        repair_mojibake("README.txt", backup="false")
    """
    try:
        # Validate file exists
        if not os.path.isfile(file_path):
            return f"Error: File not found: {file_path}"

        # Read the file as bytes to detect byte-level mojibake
        try:
            with open(file_path, "rb") as f:
                original_bytes = f.read()
        except Exception as e:
            return f"Error reading file: {str(e)}"

        # Try to decode as UTF-8 to verify it's a text file
        try:
            original_bytes.decode("utf-8")
        except UnicodeDecodeError:
            return f"Error: File {file_path} is not valid UTF-8. Cannot repair mojibake."

        # Known byte-level patterns run first; a general pass handles the rest
        byte_mojibake_map = _generate_byte_mojibake_map()

        # First try byte-level repair (for double-encoded mojibake)
        repaired_bytes = original_bytes
        byte_replacement_count = 0
        byte_replacements_made = {}

        for mojibake_bytes, correct_bytes in sorted(byte_mojibake_map.items(), key=lambda x: len(x[0]), reverse=True):
            if mojibake_bytes in repaired_bytes:
                count = repaired_bytes.count(mojibake_bytes)
                repaired_bytes = repaired_bytes.replace(mojibake_bytes, correct_bytes)
                byte_replacement_count += count
                # Store as strings for display
                try:
                    mojibake_str = mojibake_bytes.decode("utf-8", errors="replace")
                    correct_str = correct_bytes.decode("utf-8", errors="replace")
                    byte_replacements_made[mojibake_str] = (correct_str, count)
                except (UnicodeDecodeError, UnicodeEncodeError):
                    pass

        # Then repair any UTF-8 sequence mis-decoded as cp1252 or latin-1
        repaired_text, text_replacement_count, text_replacements_made = _repair_mojibake_general(
            repaired_bytes.decode("utf-8"),
            aggressive=aggressive.lower() == "true",
            two_byte=two_byte.lower() == "true",
        )

        total_replacements = byte_replacement_count + text_replacement_count

        # Check if any repairs were made
        if total_replacements == 0:
            return f"No mojibake found in {file_path}"

        # Create backup if requested
        if backup.lower() == "true":
            backup_path = file_path + ".bak"
            try:
                with open(backup_path, "wb") as f:
                    f.write(original_bytes)
            except Exception as e:
                return f"Error creating backup: {str(e)}"

        # Write repaired content
        try:
            # newline="" keeps the file's own line endings
            with open(file_path, "w", encoding="utf-8", newline="") as f:
                f.write(repaired_text)
        except Exception as e:
            return f"Error writing repaired file: {str(e)}"

        # Build summary
        summary = f"Repaired {total_replacements} mojibake character(s) in {file_path}\n"
        if backup.lower() == "true":
            summary += f"Backup saved to {file_path}.bak\n"

        if byte_replacements_made:
            summary += "\nByte-level replacements made:\n"
            for mojibake, (correct, count) in sorted(byte_replacements_made.items(), key=lambda x: x[1][1], reverse=True):
                summary += f"  {repr(mojibake):20s} → {correct:5s} ({count} occurrence(s))\n"

        if text_replacements_made:
            summary += "\nText-level replacements made:\n"
            for mojibake, (correct, count) in sorted(text_replacements_made.items(), key=lambda x: x[1][1], reverse=True):
                summary += f"  {repr(mojibake):20s} → {correct:5s} ({count} occurrence(s))\n"

        return summary

    except Exception as e:
        return f"Error repairing mojibake: {str(e)}"
