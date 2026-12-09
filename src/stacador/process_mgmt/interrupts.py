"""Turn SIGINT, SIGTERM, and SIGHUP into a clean failure, so a run can write ERR and release its LOCK."""

import logging
import os
import signal
import threading
from collections.abc import Iterator
from contextlib import contextmanager

CLEANUP_SECONDS = 8
SIGNAL_EXIT_STATUS_OFFSET = 128


def signal_exit_status(number: int) -> int:
    """Return the conventional process status for termination by a signal."""
    return SIGNAL_EXIT_STATUS_OFFSET + number


class RunInterrupted(BaseException):
    """A signal asked the run to stop."""


@contextmanager
def handled_signals(logger: logging.Logger) -> Iterator[None]:
    """Raise `RunInterrupted` on the first signal, and exit hard on the second or after the cleanup window.

    The earlier handlers come back when the block ends. Nothing is installed off the main thread.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    state: dict[str, threading.Timer | bool | None] = {"received": False, "timer": None}

    def handle(number: int, _frame: object) -> None:
        if state["received"]:
            os._exit(signal_exit_status(number))
        state["received"] = True
        logger.error(
            "Received %s. Writing the ERR record and releasing the lock (up to %d seconds). Signal again to quit now.",
            signal.Signals(number).name,
            CLEANUP_SECONDS,
        )
        timer = threading.Timer(CLEANUP_SECONDS, lambda: os._exit(signal_exit_status(number)))
        timer.daemon = True
        timer.start()
        state["timer"] = timer
        raise RunInterrupted(signal.Signals(number).name)

    previous = {
        number: signal.signal(number, handle)
        for name in ("SIGINT", "SIGTERM", "SIGHUP")
        if hasattr(signal, name) and (number := getattr(signal, name))
    }
    try:
        yield
    finally:
        timer = state["timer"]
        if isinstance(timer, threading.Timer):
            timer.cancel()
        for number, handler in previous.items():
            signal.signal(number, handler)
