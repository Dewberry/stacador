"""The one Summary of Operation that build, clear, and promote log when they finish."""

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from time import perf_counter

from stacador.constants import CLI_ERRORS
from stacador.utils.store import timestamp


def stamp(moment: datetime) -> str:
    """Format a moment the way the log does: ISO 8601, UTC, no separators."""
    return timestamp(moment, milliseconds=False)


def elapsed_text(seconds: float) -> str:
    """Format a duration as H:MM:SS.ss."""
    minutes, remainder = divmod(seconds, 60)
    hours, minutes = divmod(int(minutes), 60)
    return f"{hours}:{minutes:02d}:{remainder:05.2f}"


@dataclass
class CollectionResult:
    """The outcome for one Collection.

    Attributes:
        collection_id: The Collection's ID.
        counts: Labeled counts, such as `{"Count Items": 12}`.
        started: When work on this Collection started, if it was timed alone.
        ended: When it ended, if timed alone.
        seconds: Elapsed seconds, if timed alone.
        details: Extra lines to show under the counts.
    """

    collection_id: str
    counts: Mapping[str, int]
    started: datetime | None = None
    ended: datetime | None = None
    seconds: float | None = None
    details: Sequence[str] = ()

    def timing(self) -> list[str]:
        """Return the Time Start, Time End, and Elapsed fields, or nothing when the collection was not timed alone."""
        if self.started is None or self.ended is None or self.seconds is None:
            return []
        return [
            f"Time Start: {stamp(self.started)}",
            f"Time End: {stamp(self.ended)}",
            f"Elapsed: {elapsed_text(self.seconds)}",
        ]

    def line(self, verb: str) -> str:
        """Return the one-line completion message that the summary repeats field for field."""
        fields = [f"{label}: {count}" for label, count in self.counts.items()]
        return f"{verb} collection {self.collection_id}: " + ", ".join([*fields, *self.timing()])

    def lines(self) -> list[str]:
        """Return this collection's block of the summary."""
        counts = [f"{label}: {count}" for label, count in self.counts.items()]
        return [f"Collection: {self.collection_id}", *self.timing(), *counts, *self.details]


class OperationSummary:
    """Collects the results of one `build`, `clear`, or `promote` run and renders them as text.

    Pass one to a command's `summary` argument, then call `render`.

    Attributes:
        operation: The command name, such as `"build"`.
        status: `"failed"` until the command reports otherwise.
        details: Extra summary lines for the whole run.
        collections: One `CollectionResult` per Collection the command handled.
        started: When the run started, in UTC.
    """

    def __init__(self, operation: str) -> None:
        """Initialize an operation summary and start its timer.

        Args:
            operation: Command name, such as `"build"`, `"clear"`, or `"promote"`.
        """
        self.operation = operation
        self.status = "failed"
        self.details: list[str] = []
        self.collections: list[CollectionResult] = []
        self.started = datetime.now(timezone.utc)
        self._clock = perf_counter()

    def render(self) -> str:
        """Render the operation, timing, details, and Collection results.

        Returns:
            The Summary of Operation formatted as text for logging or display.
        """
        lines = [
            "Summary of Operation:",
            f"    Operation: {self.operation}",
            f"    Status: {self.status}",
            f"    Time Start: {stamp(self.started)}",
            f"    Time End: {stamp(datetime.now(timezone.utc))}",
            f"    Elapsed: {elapsed_text(perf_counter() - self._clock)}",
            *(f"    {detail}" for detail in self.details),
        ]
        if self.collections:
            lines.extend(["", "    Collections:"])
            for number, result in enumerate(self.collections):
                if number:
                    lines.append("")
                lines.extend(f"        {line}" for line in result.lines())
        return "\n".join(lines)


def run_with_summary(
    operation: str,
    action: Callable[[OperationSummary], str],
    logger: logging.Logger,
    errors: tuple[type[BaseException], ...] = CLI_ERRORS,
) -> int:
    """Run a command, log one failure line instead of a traceback, and always log the Summary of Operation."""
    summary = OperationSummary(operation)
    try:
        summary.status = action(summary)
        return 0
    except errors as error:
        logger.error("%s failed: %s", operation.capitalize(), error)
        return 1
    finally:
        if summary.status == "failed":
            logger.error(summary.render())
        else:
            logger.info(summary.render())
            logger.info("complete")
