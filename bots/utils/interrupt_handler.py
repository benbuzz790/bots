"""Interrupt handling utilities for making blocking operations interruptible.

This module provides utilities to make blocking operations (like API calls)
interruptible with Ctrl-C (KeyboardInterrupt).
"""

import ctypes
import sys
import threading
from typing import Callable, TypeVar

T = TypeVar("T")

# How long to wait, after forwarding Ctrl+C, before saying that the operation is still running.
STILL_RUNNING_NOTICE_SECONDS = 2.0


def _raise_in_thread(thread: threading.Thread, exc_type: type, done: threading.Event) -> bool:
    """Ask the interpreter to raise exc_type inside another thread.

    The exception arrives when that thread next runs Python bytecode, which is the same
    rule as for Ctrl+C on the main thread: a blocking C call has to return first.

    `done` is the worker's own completion event. It decides whether the worker is still
    running, not `thread.is_alive()`: on CPython 3.12 a Ctrl+C that interrupts
    `Thread.join()` can leave the thread marked as stopped while its function still runs.

    Returns:
        bool: True if the request was accepted (the worker has not finished).
    """
    if thread.ident is None or done.is_set():
        return False
    return ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(thread.ident), ctypes.py_object(exc_type)) == 1


class InterruptibleOperation:
    """Wrapper to make blocking operations interruptible with Ctrl-C."""

    def __init__(self, check_interval: float = 0.1):
        """Initialize the interruptible operation handler.

        Args:
            check_interval: How often to check for interrupts (in seconds)
        """
        self.check_interval = check_interval
        self._interrupted = False
        self._result = None
        self._exception = None
        self._thread = None
        # Set by the worker itself when its function has returned or raised. Waits use
        # this, not Thread.join()/is_alive(): a Ctrl+C during join() can leave the thread
        # marked as stopped while the function is still running.
        self._done = threading.Event()

    def run(self, func: Callable[..., T], *args, **kwargs) -> T:
        """Run a function in a way that can be interrupted with Ctrl-C.

        Args:
            func: The function to run
            *args: Positional arguments for the function
            **kwargs: Keyword arguments for the function

        Returns:
            The result of the function

        Ctrl-C is forwarded to the function: KeyboardInterrupt is raised inside the
        worker thread, so the function's own interrupt handling runs (a bot records a
        result for every pending tool call), exactly as if it had been called on the
        main thread. This call then waits for the worker to stop. It does not return
        while the worker is still running unless the user presses Ctrl-C a second time,
        and then it says that the operation is still running.

        Raises:
            KeyboardInterrupt: If Ctrl-C is pressed during execution
            Exception: Any exception raised by the function
        """
        self._result = None
        self._exception = None
        self._interrupted = False
        done = threading.Event()
        self._done = done

        # Run the function in a separate thread
        def target():
            """Executes a function with provided arguments and captures the result or any exception.

            This method serves as a target function for thread execution, safely calling
            the wrapped function and storing either the successful result or any raised
            exception for later retrieval.

            Raises:
                Exception: Any exception raised by the wrapped function is caught and
                    stored in self._exception rather than being propagated. So is a
                    KeyboardInterrupt (e.g. a tool's Ctrl+C), which the waiting thread
                    re-raises instead of returning None.
            """
            try:
                try:
                    try:
                        self._result = func(*args, **kwargs)
                    except (Exception, KeyboardInterrupt) as e:
                        self._exception = e
                finally:
                    done.set()
            except KeyboardInterrupt:
                # A forwarded Ctrl+C that arrived after func had already finished.
                done.set()

        self._thread = threading.Thread(target=target, daemon=True)
        self._thread.start()

        # Wait for completion, checking for interrupts periodically
        while not done.is_set():
            try:
                self._wait(self.check_interval)
            except KeyboardInterrupt:
                self._interrupted = True
                self._stop_worker()
                break
        # The function has finished; the thread only has to unwind now.
        self._thread.join()

        if self._interrupted:
            if isinstance(self._exception, KeyboardInterrupt):
                raise self._exception
            # The worker finished (or failed) before the interrupt reached it. The user
            # still asked to stop, so do not hand back a result as if nothing happened.
            raise KeyboardInterrupt("Operation interrupted by user") from self._exception

        # Check if an exception occurred in the thread
        if self._exception is not None:
            raise self._exception

        return self._result

    def _wait(self, timeout: float) -> bool:
        """Wait up to `timeout` seconds for the worker's function to finish.

        A Ctrl+C in the calling thread raises KeyboardInterrupt from here.

        Returns:
            bool: True if the function has finished.
        """
        return self._done.wait(timeout)

    def _stop_worker(self) -> None:
        """Forward Ctrl+C to the worker thread and wait until it has stopped.

        Raises:
            KeyboardInterrupt: If the user presses Ctrl+C again while the worker is
                still running. The message says that the operation continues.
        """
        _raise_in_thread(self._thread, KeyboardInterrupt, self._done)
        waited = 0.0
        told = False
        try:
            while not self._done.is_set():
                self._wait(self.check_interval)
                waited += self.check_interval
                if not told and waited >= STILL_RUNNING_NOTICE_SECONDS and not self._done.is_set():
                    told = True
                    print(
                        "\nInterrupt sent. The current tool call is still running; waiting for it to stop. "
                        "Press Ctrl+C again to stop waiting (the tool will keep running).",
                        file=sys.stderr,
                    )
        except KeyboardInterrupt:
            message = (
                "Stopped waiting, but the interrupted operation is STILL RUNNING in the background "
                "and can still change files. The conversation may be updated when it finishes."
            )
            print(f"\n{message}", file=sys.stderr)
            raise KeyboardInterrupt(message) from None


def make_interruptible(func: Callable[..., T], check_interval: float = 0.1) -> Callable[..., T]:
    """Decorator to make a function interruptible with Ctrl-C.

    Args:
        func: The function to make interruptible
        check_interval: How often to check for interrupts (in seconds)

    Returns:
        A wrapped version of the function that can be interrupted

    Example:
        @make_interruptible
        def long_running_operation():
            # This can now be interrupted with Ctrl-C
            return api_call()
    """

    def wrapper(*args, **kwargs) -> T:
        """Executes a function within an interruptible operation handler.

        Creates an InterruptibleOperation instance with the specified check interval
        and runs the provided function with its arguments through the handler.

        Returns:
            T: The return value from the executed function.
        """
        handler = InterruptibleOperation(check_interval=check_interval)
        return handler.run(func, *args, **kwargs)

    wrapper.__name__ = func.__name__
    wrapper.__doc__ = func.__doc__
    return wrapper


def run_interruptible(func: Callable[..., T], *args, check_interval: float = 0.1, **kwargs) -> T:
    """Run a function in an interruptible way.

    This is a convenience function that creates an InterruptibleOperation
    and runs the function.

    Args:
        func: The function to run
        *args: Positional arguments for the function
        check_interval: How often to check for interrupts (in seconds)
        **kwargs: Keyword arguments for the function

    Returns:
        The result of the function

    Raises:
        KeyboardInterrupt: If Ctrl-C is pressed during execution
        Exception: Any exception raised by the function

    Example:
        result = run_interruptible(bot.respond, "Hello", check_interval=0.1)
    """
    handler = InterruptibleOperation(check_interval=check_interval)
    return handler.run(func, *args, **kwargs)
