"""The catalog-wide lock and the run records that build, clear, and promote share."""

import json
import logging
import re
import time
import traceback
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from types import TracebackType
from typing import Any

from stacador.constants import JSON_MEDIA_TYPE
from stacador.process_mgmt.run_log import RunLog
from stacador.utils.store import Store, timestamp

LOGGER = logging.getLogger("stacador.metalog")
RUN_ID = re.compile(r"\d{8}T\d{6}Z\.\d{3}")
CHECK_SECONDS = 30.0


class RunBlockedError(ValueError):
    """Another run's LOCK stops this run, or a status file it depends on changed."""


def tool_info() -> dict[str, str]:
    """Return the cdor name and the version of the installed stacador package, which comes from pyproject.toml."""
    try:
        installed = version("stacador")
    except PackageNotFoundError:
        installed = "unknown"
    return {"name": "cdor", "package": "stacador", "version": installed}


def dump(document: object) -> bytes:
    """Serialize a record as indented JSON."""
    return (json.dumps(document, indent=2, default=str) + "\n").encode("utf-8")


class RunLock:
    """One LOCK file in the catalog's lock root that stops any other build, clear, or promote.

    S3 has no lock primitive, so a run writes its LOCK, lists the folder again, and the lowest run ID keeps its LOCK
    when two runs start together. Later `check` calls notice a LOCK that appeared or went missing.
    """

    def __init__(
        self,
        store: Store,
        lock_root: str,
        operation: str,
        run_id: str,
        record: dict[str, Any],
        *,
        interval: float = CHECK_SECONDS,
    ) -> None:
        """Keep the folder to lock in and the record the LOCK and BLOCKED files carry."""
        self.store = store
        self.lock_root = lock_root
        self.operation = operation
        self.run_id = run_id
        self.record = record
        self.interval = interval
        self.held = False
        self._checked = time.monotonic()

    def url(self, kind: str) -> str:
        """Return this run's LOCK or BLOCKED file URL."""
        return f"{self.lock_root}{self.operation}.{self.run_id}.{kind}.json"

    @property
    def _key(self) -> tuple[str, str]:
        return self.run_id, self.url("LOCK")

    def _locks(self) -> list[tuple[str, str]]:
        pattern = re.compile(rf"[a-z]+\.({RUN_ID.pattern})\.LOCK\.json")
        return sorted(
            (match.group(1), url)
            for url in self.store.list_dir(self.lock_root)
            if (match := pattern.fullmatch(url.rsplit("/", 1)[-1]))
        )

    def acquire(self) -> None:
        """Write the LOCK unless another run holds one, then recheck and yield to an older run.

        Raises:
            RunBlockedError: Another LOCK exists. It names every LOCK found and the BLOCKED file it wrote.
        """
        existing = self._locks()
        if existing:
            self._block(existing)
        self.store.write(self.url("LOCK"), dump(self.record), JSON_MEDIA_TYPE)
        self.held = True
        older = [entry for entry in self._locks() if entry < self._key]
        if older:
            self.release()
            self._block(older)
        self._checked = time.monotonic()

    def check(self, *, force: bool = False) -> None:
        """Stop the run when an older run's LOCK appeared or this run's LOCK went missing.

        It lists the folder at most once per interval unless `force` is set, so callers may call it freely.

        Raises:
            RunBlockedError: A status file changed. It names each one.
        """
        if not self.held or (not force and time.monotonic() - self._checked < self.interval):
            return
        self._checked = time.monotonic()
        locks = self._locks()
        older = [entry for entry in locks if entry < self._key]
        own_missing = self.url("LOCK") not in {url for _, url in locks}
        if own_missing or older:
            lines = [f"{self.operation.capitalize()} status files changed during the run:"]
            if own_missing:
                lines.append(f"  This run's LOCK is missing: {self.url('LOCK')}")
            lines.extend(f"  LOCK: {url}" for _, url in older)
            raise RunBlockedError("\n".join(lines))

    def release(self) -> None:
        """Delete this run's LOCK."""
        self.store.delete(self.url("LOCK"))
        self.held = False

    def _block(self, entries: list[tuple[str, str]]) -> None:
        files = [url for _, url in entries]
        blocked = self.url("BLOCKED")
        name = self.operation.capitalize()
        LOGGER.error("%s blocked. Relevant status files:", name)
        for url in files:
            LOGGER.error("  LOCK: %s", url)
        LOGGER.error("  BLOCKED: %s", blocked)
        record = {**self.record, "note": f"Blocked by existing lock(s): {files}", "blocking_status_files": files}
        self.store.write(blocked, dump(record), JSON_MEDIA_TYPE)
        raise RunBlockedError(
            "\n".join([f"{name} blocked by status files:", *(f"  LOCK: {u}" for u in files), f"  BLOCKED: {blocked}"])
        )


class OperationRun:
    """The lock and the PLAN, COMPLETE, ERR, and LOG records of one build or clear run.

    A dry run writes nothing. Records go in the destination's `metalog/`, and the LOCK goes in the lock root.
    Call `acquire` when the run is ready to change anything, set `summary` before leaving the block, and leave
    the block to write COMPLETE, or ERR when it raised.
    """

    def __init__(
        self,
        store: Store,
        operation: str,
        metalog: str,
        lock_root: str,
        args: dict[str, Any],
        *,
        dry_run: bool,
        run_id: str | None = None,
    ) -> None:
        """Prepare the records and the lock without writing anything."""
        self.store = store
        self.operation = operation
        self.metalog = metalog
        self.dry_run = dry_run
        self.run_id = run_id or timestamp(datetime.now(timezone.utc))
        self.summary: dict[str, Any] = {}
        self.record: dict[str, Any] = {
            "note": f"{operation.capitalize()} is running",
            "command": {"tool": operation, "args": args},
            "tool": tool_info(),
        }
        self.lock = RunLock(store, lock_root, operation, self.run_id, self.record)
        self._log: RunLog | None = None
        self._plan_url: str | None = None

    def url(self, kind: str, extension: str = "json") -> str:
        """Return this run's record URL."""
        return f"{self.metalog}{self.operation}.{self.run_id}.{kind}.{extension}"

    def __enter__(self) -> "OperationRun":
        """Start capturing the run's log."""
        if not self.dry_run:
            self._log = RunLog(self, keep=False)
        return self

    def acquire(self) -> None:
        """Take the LOCK, unless this is a dry run or the run already holds it."""
        if not self.dry_run and not self.lock.held:
            self.lock.acquire()
            if self._log is not None:
                self._log.keep = True

    def check(self, *, force: bool = False) -> None:
        """Look for status files that should stop the run."""
        self.lock.check(force=force)

    def plan(self, summary: dict[str, Any]) -> None:
        """Write the PLAN record once the run knows what it will change."""
        if self.lock.held:
            self._plan_url = self.url("PLAN")
            self.store.write(self._plan_url, dump({**self.record, "summary": summary}), JSON_MEDIA_TYPE)

    def save_log(self, content: bytes) -> None:
        """Keep the run's log beside its records."""
        self.store.write(self.url("LOG", "log"), content, "text/plain")

    def __exit__(
        self, exc_type: type[BaseException] | None, error: BaseException | None, tb: TracebackType | None
    ) -> None:
        """Write COMPLETE or ERR, release the LOCK, and keep the log."""
        try:
            if self.lock.held:
                self._finish(error)
        finally:
            if self._log is not None:
                self._log.close()

    def _finish(self, error: BaseException | None) -> None:
        name = self.operation.capitalize()
        if error is None:
            kind, record = "COMPLETE", {**self.record, "note": f"{name} completed", "summary": self.summary}
        else:
            kind = "ERR"
            record = {
                **self.record,
                "note": f"{name} failed. Partly written output was left in place.",
                "err_msg": f"{type(error).__name__}: {error}",
                "err_tb": "".join(traceback.format_exception(error)),
                "plan_file": self._plan_url,
            }
        try:
            self.store.write(self.url(kind), dump(record), JSON_MEDIA_TYPE)
        except Exception as write_error:  # noqa: BLE001
            LOGGER.error("Could not write the %s record: %s", kind, write_error)
        try:
            self.lock.release()
        except Exception as delete_error:  # noqa: BLE001
            LOGGER.error("Could not delete the LOCK file: %s", delete_error)
