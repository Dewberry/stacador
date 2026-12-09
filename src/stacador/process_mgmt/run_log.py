"""Capture everything a run logs, and keep a copy beside the run's records when asked."""

import logging
import tempfile
from pathlib import Path
from typing import Protocol


class LogSink(Protocol):
    """Anything that can keep a finished run's log text."""

    def save_log(self, content: bytes) -> None:
        """Keep the log beside the run's records."""


class RunLog:
    """Capture everything stacador logs during the run in a temp file, and keep a copy beside the run's records when asked.

    It listens on the `stacador` logger, so the log is complete whatever the host application configured.
    """

    def __init__(self, sink: LogSink, *, keep: bool) -> None:
        """Start capturing the `stacador` logger, at INFO or more detailed."""
        self.sink = sink
        self.keep = keep
        with tempfile.NamedTemporaryFile("w", suffix=".log", delete=False, dir=Path.home()) as file:
            self.path = Path(file.name)
        self.handler = logging.FileHandler(self.path)
        self.handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s: %(message)s"))
        self.logger = logging.getLogger("stacador")
        self.previous_level = self.logger.level
        if self.logger.getEffectiveLevel() > logging.INFO:
            self.logger.setLevel(logging.INFO)
        self.logger.addHandler(self.handler)

    def close(self) -> None:
        """Stop capturing, save the log when kept, and delete the temp file."""
        self.logger.removeHandler(self.handler)
        self.logger.setLevel(self.previous_level)
        self.handler.close()
        if self.keep:
            try:
                self.sink.save_log(self.path.read_bytes())
            except Exception as error:  # noqa: BLE001
                logging.getLogger("stacador.metalog").warning("Could not save the run log: %s", error)
        self.path.unlink(missing_ok=True)
