"""InterruptibleOperation waits on the worker's own completion event (PR #273 review).

On CPython 3.12 a real Ctrl+C that interrupts Thread.join() can leave the thread marked
as stopped (is_alive() is False) while its function is still running. The handler must
not trust is_alive(): it must still forward the interrupt, wait for the function to
finish, and only then join the thread.
"""

import threading
import time

import pytest

import bots.utils.interrupt_handler as interrupt_handler
from bots.utils.interrupt_handler import InterruptibleOperation


class _ReportsStoppedThread(threading.Thread):
    """A thread whose is_alive() says False while its function still runs.

    This is the state a Ctrl+C during Thread.join() can leave behind on CPython 3.12.
    """

    def is_alive(self):
        return False


@pytest.fixture
def stopped_looking_threads(monkeypatch):
    monkeypatch.setattr(interrupt_handler.threading, "Thread", _ReportsStoppedThread)


def _interrupt_once(monkeypatch):
    """Make the caller's first wait raise KeyboardInterrupt, like one Ctrl+C."""
    original_wait = InterruptibleOperation._wait
    left = {"n": 1}

    def wait(self, timeout):
        if left["n"] > 0 and not self._done.is_set():
            left["n"] -= 1
            time.sleep(0.05)  # let the worker get going
            raise KeyboardInterrupt()
        return original_wait(self, timeout)

    monkeypatch.setattr(InterruptibleOperation, "_wait", wait)


def test_run_waits_for_the_function_even_if_the_thread_looks_stopped(stopped_looking_threads):
    def slow():
        time.sleep(0.2)
        return "done"

    assert InterruptibleOperation(check_interval=0.01).run(slow) == "done"


def test_ctrl_c_is_forwarded_and_waited_for_even_if_the_thread_looks_stopped(stopped_looking_threads, monkeypatch):
    seen = {}

    def tool():
        try:
            for _ in range(2000):
                time.sleep(0.005)
            seen["finished"] = True
        except KeyboardInterrupt:
            time.sleep(0.2)  # cleanup, e.g. recording cancellation results
            seen["cleanup_done"] = True
            raise

    _interrupt_once(monkeypatch)
    op = InterruptibleOperation(check_interval=0.01)
    with pytest.raises(KeyboardInterrupt):
        op.run(tool)

    # The interrupt reached the worker, and run() returned only after its cleanup.
    assert seen == {"cleanup_done": True}
    assert op._done.is_set()


def test_interrupt_is_not_sent_after_the_function_has_finished():
    done = threading.Event()
    done.set()
    thread = threading.Thread(target=lambda: None)
    thread.start()
    thread.join()
    assert interrupt_handler._raise_in_thread(thread, KeyboardInterrupt, done) is False
