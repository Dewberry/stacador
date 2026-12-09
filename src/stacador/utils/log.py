"""A ready-made console log format for the `cdor` command and for scripts that use stacador as a library."""

import logging


class _ISOFormatter(logging.Formatter):
    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        timestamp = super().formatTime(record, datefmt)
        return timestamp[:-5] + "Z" if timestamp.endswith(("+0000", "-0000")) else timestamp


def configure_logging(command: str | None = None, level: int = logging.INFO) -> None:
    """Configure console logging in the same format used by `cdor`.

    It sets up the root logger with `logging.basicConfig`, so it does nothing when the application has already
    configured logging. An application that manages its own logging does not need it, because stacador only
    logs to the `stacador` logger and its children.

    Args:
        command: Command name to include on each log line, or `None` to omit it.
        level: Minimum logging level, such as `logging.INFO` or `logging.DEBUG`.
    """
    handler = logging.StreamHandler()
    label = f"{command}: " if command else ""
    handler.setFormatter(_ISOFormatter(f"%(asctime)s {label}%(levelname)s: %(message)s", "%Y%m%dT%H%M%S%z"))
    logging.basicConfig(
        level=level,
        handlers=[handler],
    )
