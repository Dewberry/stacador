"""Own a tier's metalog: the lock, version numbers, and every PLAN, COMPLETE, ERR, BLOCKED, and LOG record."""

import json
import logging
import re
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from botocore.exceptions import ClientError

from stacador.constants import JSON_MEDIA_TYPE
from stacador.ops.datafiles.operations import Outcome
from stacador.process_mgmt.interrupts import CLEANUP_SECONDS
from stacador.process_mgmt.metalog import RUN_ID, RunBlockedError, RunLock
from stacador.semver import SemVer, SemVerSeries
from stacador.stac import layout
from stacador.utils.paths import external
from stacador.utils.schema import json_object
from stacador.utils.store import Store

LOGGER = logging.getLogger("stacador.promote")
ERROR_WRITE_RETRY_ATTEMPTS = 5
ERROR_WRITE_RETRY_WAIT_SECONDS = 0.5
ERROR_WRITE_CLEANUP_RESERVE_SECONDS = 2


class PromotionError(RuntimeError):
    """Raised when a promotion run has to stop before it publishes, such as when promoted hrefs would be broken."""


def retry(
    action: Callable[[], object], *, attempts: int, seconds: float, wait: float = ERROR_WRITE_RETRY_WAIT_SECONDS
) -> None:
    """Run `action`, retrying any error every `wait` seconds until `attempts` or `seconds` run out, then raise it."""
    start = time.monotonic()
    for attempt in range(1, attempts + 1):
        try:
            action()
            return
        except Exception:
            if attempt == attempts or time.monotonic() - start >= seconds:
                raise
            time.sleep(wait)


def _dump(document: object) -> bytes:
    return (json.dumps(document, indent=2, default=str) + "\n").encode("utf-8")


def _safe_dump(document: dict[str, Any]) -> bytes:
    """Serialize an ERR record, dropping keys that cannot be written."""
    try:
        return _dump(document)
    except (TypeError, ValueError, OverflowError, MemoryError) as error:
        kept, omitted = {}, []
        for key, value in document.items():
            try:
                json.dumps(value, default=str)
                kept[key] = value
            except (TypeError, ValueError, OverflowError, MemoryError):
                omitted.append(key)
        kept["note_omitted"] = f"Omitted unserializable keys {omitted}: {type(error).__name__}"
        return _dump(kept)


@dataclass(frozen=True)
class PreviousRun:
    """What the last COMPLETE run left: per-Collection state and the file records still in force."""

    state: dict[str, dict[str, str]] = field(default_factory=dict)
    files: list[dict[str, Any]] = field(default_factory=list)

    def copied(self) -> dict[str, dict[str, Any]]:
        """Return the newest record for each source file whose bytes are at the target."""
        return {
            record["src_path"]: record
            for record in self.files
            if record.get("outcome") in {Outcome.COPY, Outcome.UNCHANGED, Outcome.ALREADY_PRESENT}
        }

    def completed_operations(self) -> dict[tuple[str, tuple[str, ...]], dict[str, Any]]:
        """Index completed operation records by mode and physical source set."""
        completed = {}
        for record in self.files:
            if record.get("outcome") in {Outcome.DROPPED, Outcome.MISSING_SOURCE}:
                continue
            sources = record.get("src_paths") or ([record["src_path"]] if record.get("src_path") else [])
            if sources and all(isinstance(source, str) for source in sources):
                completed[(record.get("mode", "copy"), tuple(sorted(sources)))] = record
        return completed


@dataclass
class TierHistory:
    """The metalog of one promotion run in one tier."""

    store: Store
    metalog: str
    run_id: str
    lock: dict[str, Any]
    stage: str = "start"
    completed_stages: list[str] = field(default_factory=list)
    plan_url: str | None = None
    lock_root: str | None = None
    locks: RunLock = field(init=False)

    def __post_init__(self) -> None:
        """Share the catalog-wide LOCK folder with build and clear, or use the metalog when none is given."""
        self.locks = RunLock(self.store, self.lock_root or self.metalog, "promote", self.run_id, self.lock)

    @property
    def lock_written(self) -> bool:
        """Whether this run holds the LOCK."""
        return self.locks.held

    @lock_written.setter
    def lock_written(self, held: bool) -> None:
        self.locks.held = held

    def url(self, kind: str, extension: str = "json") -> str:
        """Return this run's metalog file URL for one record kind."""
        return f"{self.metalog}promote.{self.run_id}.{kind}.{extension}"

    def advance(self, stage: str) -> None:
        """Mark the current stage done and start the next."""
        if self.stage != "start":
            self.completed_stages.append(self.stage)
        self.stage = stage
        LOGGER.info("Promotion stage: %s", stage)
        self.check()

    def check(self, *, force: bool = False) -> None:
        """Stop the run when another run's status files say it should not continue."""
        try:
            self.locks.check(force=force)
        except RunBlockedError as error:
            raise PromotionError(str(error)) from None

    def _runs(self, kind: str) -> list[tuple[str, str]]:
        pattern = re.compile(rf"promote\.({RUN_ID.pattern})\.{kind}\.json")
        return sorted(
            (match.group(1), url)
            for url in self.store.list(self.metalog)
            if (match := pattern.fullmatch(url.rsplit("/", 1)[-1]))
        )

    def acquire(self) -> None:
        """Write our LOCK unless another run holds one, naming every status file when it is blocked."""
        try:
            self.locks.acquire()
        except RunBlockedError as error:
            raise PromotionError(str(error)) from None

    def _release(self) -> None:
        self.locks.release()

    def next_version(self, series: SemVerSeries, target_stac: str) -> SemVer:
        """Return `<major>.<minor>` one past any minor used by COMPLETE, ERR, or versioned files at the target.

        The first minor is 1 for major 0 (0.1, 0.2) and 0 otherwise (1.0, 1.1).
        """
        recorded: list[SemVer] = []
        for kind in ("COMPLETE", "ERR"):
            for _, url in self._runs(kind):
                try:
                    version = json.loads(self.store.read(url)).get("version")
                    if isinstance(version, str):
                        recorded.append(SemVer.from_str(version))
                except (ValueError, OSError, ClientError):
                    continue
        published = (layout.published_version(url) for url in self.store.list(target_stac))
        return series.next((*recorded, *published))

    def previous(self) -> PreviousRun:
        """Read the newest COMPLETE record, or return an empty history."""
        completes = self._runs("COMPLETE")
        if not completes:
            return PreviousRun()
        record = json_object(self.store.read(completes[-1][1]), completes[-1][1])
        plan = record.get("plan", {})
        return PreviousRun(record.get("state", {}), [*plan.get("carried_files", []), *plan.get("files", [])])

    def write_plan(self, version: SemVer, summary: dict[str, Any], files: list[dict[str, Any]]) -> None:
        """Write the PLAN record before any data is copied."""
        self.plan_url = self.url("PLAN")
        record = {**self.lock, "version": version.as_str(), "summary": summary, "files": files}
        self.store.write(self.plan_url, _dump(record), JSON_MEDIA_TYPE)

    def complete(
        self,
        version: SemVer,
        summary: dict[str, Any],
        files: list[dict[str, Any]],
        state: dict[str, dict[str, str]],
        previous: PreviousRun,
        kept: set[str],
    ) -> None:
        """Write COMPLETE, carrying earlier file records for kept Collections, then release the lock."""
        record = {
            **self.lock,
            "note": "Promotion completed",
            "version": version.as_str(),
            "summary": summary,
            "plan": {
                "file": external(self.plan_url) if self.plan_url else None,
                "files": files,
                "carried_files": [record for record in previous.files if record.get("collection") in kept],
            },
            "state": state,
        }
        self.store.write(self.url("COMPLETE"), _dump(record), JSON_MEDIA_TYPE)
        self._release()

    def unchanged(self, note: str, summary: dict[str, Any], previous: PreviousRun) -> None:
        """Write a COMPLETE that publishes nothing and consumes no version."""
        record = {
            **self.lock,
            "note": note,
            "version": None,
            "summary": summary,
            "state": previous.state,
            "plan": {"files": [], "carried_files": previous.files},
        }
        self.store.write(self.url("COMPLETE"), _dump(record), JSON_MEDIA_TYPE)
        self._release()

    def fail(self, error: BaseException, version: SemVer | None, files: list[dict[str, Any]] | None) -> None:
        """Write the ERR record within the cleanup window, retrying a few times, then release the lock."""
        record: dict[str, Any] = {
            **self.lock,
            "note": "Promotion failed. Temporary files and partially published files were left in place.",
            "err_msg": f"{type(error).__name__}: {error}",
            "err_tb": "".join(traceback.format_exception(error)),
            "failed_stage": self.stage,
            "completed_stages": self.completed_stages,
            "plan_file": external(self.plan_url) if self.plan_url else None,
            "version": version.as_str() if version else None,
        }
        if files is not None:
            record["partial_files"] = files
        content = _safe_dump(record)
        try:
            retry(
                lambda: self.store.write(self.url("ERR"), content, JSON_MEDIA_TYPE),
                attempts=ERROR_WRITE_RETRY_ATTEMPTS,
                seconds=CLEANUP_SECONDS - ERROR_WRITE_CLEANUP_RESERVE_SECONDS,
            )
        except Exception as write_error:  # noqa: BLE001
            LOGGER.error("Could not write the ERR record: %s", write_error)
        if self.lock_written:
            try:
                self._release()
            except Exception as delete_error:  # noqa: BLE001
                LOGGER.error("Could not delete the LOCK file: %s", delete_error)

    def save_log(self, content: bytes) -> None:
        """Keep the run's log beside its records."""
        self.store.write(self.url("LOG", "log"), content, "text/plain")
