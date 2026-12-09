"""What a promotion run reports about itself: copy progress, and a log file kept with the run's records."""

import logging
import time

from stacador.process_mgmt.run_log import RunLog as RunLog

LOGGER = logging.getLogger("stacador.promote.run")
DEFAULT_LOG_INTERVAL_SECONDS = 15.0
PERCENT = 100
DECIMAL_BYTES_PER_GIGABYTE = 1_000_000_000


class CopyProgress:
    """Log data-file operation progress, at most once per interval and again when it finishes."""

    def __init__(
        self,
        files: int,
        size: int,
        *,
        interval: float = DEFAULT_LOG_INTERVAL_SECONDS,
        verb: str = "Copied",
        noun: str = "files",
    ) -> None:
        """Expect `files` work items of `size` bytes and log at most every `interval` seconds."""
        self.files = files
        self.size = size
        self.interval = interval
        self.verb = verb
        self.noun = noun
        self.done_files = 0
        self.done_size = 0
        self.last = time.monotonic()

    def add(self, size: int) -> None:
        """Count one finished file and log when it is time."""
        self.done_files += 1
        self.done_size += size
        now = time.monotonic()
        if self.done_files == self.files or now - self.last >= self.interval:
            self.last = now
            LOGGER.info(
                "%s %d of %d %s (%.1f%%), %.1f of %.1f GB (%.1f%%)",
                self.verb,
                self.done_files,
                self.files,
                self.noun,
                PERCENT * self.done_files / self.files,
                self.done_size / DECIMAL_BYTES_PER_GIGABYTE,
                self.size / DECIMAL_BYTES_PER_GIGABYTE,
                PERCENT * self.done_size / (self.size or 1),
            )
