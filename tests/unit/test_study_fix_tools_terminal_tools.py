"""Regression tests for terminal_tools bugs found in the repo study (fix/study-major-bugs)."""

import io
import os
import shutil
import sys
from queue import Queue

import pytest

from bots.tools.terminal_tools import PowerShellSession


class TestPostExecutionBomCleanupReturnsCount:
    """_post_execution_bom_cleanup must return an int, also when the command writes files."""

    def test_returns_int_for_redirection(self, tmp_path):
        session = PowerShellSession()
        (tmp_path / "out.txt").write_bytes(b"\xef\xbb\xbfhello")
        result = session._post_execution_bom_cleanup("'hello' > out.txt", str(tmp_path))
        assert isinstance(result, int)
        assert result >= 1
        assert (tmp_path / "out.txt").read_bytes() == b"hello"

    def test_returns_zero_without_file_operations(self, tmp_path):
        session = PowerShellSession()
        assert session._post_execution_bom_cleanup("Get-Date", str(tmp_path)) == 0


class TestBomRemoverReturnsCounts:
    def test_directory_and_pattern_return_counts(self, tmp_path):
        from bots.tools.terminal_tools import BOMRemover

        (tmp_path / "a.txt").write_bytes(b"\xef\xbb\xbfa")
        (tmp_path / "b.csv").write_bytes(b"\xef\xbb\xbfb")
        assert BOMRemover.remove_bom_from_directory(str(tmp_path), recursive=False) == 2
        (tmp_path / "c.txt").write_bytes(b"\xef\xbb\xbfc")
        assert BOMRemover.remove_bom_from_pattern(str(tmp_path / "*.txt")) == 1
        assert BOMRemover.remove_bom_from_pattern(str(tmp_path / "*.json")) == 0


class _BinaryStdin:
    """Binary pipe stand-in: rejects str like a real bufsize=0 subprocess pipe, and answers a dir query."""

    def __init__(self, output_queue):
        self._buffer = io.BytesIO()
        self._queue = output_queue

    def write(self, data):
        self._buffer.write(data)  # raises TypeError for str, like the real pipe
        text = data.decode("utf-8")
        delimiter = text.split("Write-Output '")[1].split("'")[0]
        self._queue.put(r"C:\changed\directory")
        self._queue.put(delimiter)

    def flush(self):
        pass


class _FakeProcess:
    def __init__(self, output_queue):
        self.stdin = _BinaryStdin(output_queue)


class TestGetCurrentDirectoryWritesBytes:
    def test_directory_query_reaches_binary_pipe(self):
        session = PowerShellSession()
        session._output_queue = Queue()
        session._process = _FakeProcess(session._output_queue)
        session._current_directory = r"C:\stale"
        try:
            assert session._get_current_directory() == r"C:\changed\directory"
        finally:
            session._process = None


@pytest.mark.skipif(os.name != "nt" or shutil.which("powershell") is None, reason="needs Windows PowerShell")
class TestDefaultEncodingValidOnWindowsPowerShell:
    def test_set_content_works_and_writes_no_bom(self, tmp_path):
        with PowerShellSession() as session:
            session.execute(f"Set-Location -LiteralPath '{tmp_path}'", timeout=30)
            output = session.execute("'hello' | Set-Content enc_test.txt; 'world' | Out-File enc_test2.txt", timeout=30)
        assert "Errors:" not in output, output
        assert (tmp_path / "enc_test.txt").read_bytes().startswith(b"hello")
        assert (tmp_path / "enc_test2.txt").read_bytes().startswith(b"world")

    def test_output_has_directory_header_after_file_write(self, tmp_path):
        with PowerShellSession() as session:
            session.execute(f"Set-Location -LiteralPath '{tmp_path}'", timeout=30)
            output = session.execute("'x' > header_test.txt", timeout=30)
        assert output.splitlines()[0].startswith(str(tmp_path)), output


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
