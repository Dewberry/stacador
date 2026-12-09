"""Describe planned and completed data-file operations without depending on a promotion Tier."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from stacador.utils.paths import external
from stacador.utils.store import Stat


class Outcome(StrEnum):
    """What a data-file operation does with its physical inputs."""

    COPY = "copy"
    PROCESS = "process"
    UNCHANGED = "unchanged"
    ALREADY_PRESENT = "already-present"
    DROPPED = "dropped"
    MISSING_SOURCE = "missing-source"


@dataclass(frozen=True)
class OperationInput:
    """One physical source file consumed by an operation."""

    href: str
    stat: Stat


@dataclass
class OperationOutput:
    """One physical target file produced or retained by an operation."""

    href: str
    stat: Stat | None = None
    md5sum: str | None = None
    etag: str | None = None


@dataclass
class DataFileOperation:
    """One logical data asset operation, with its physical inputs, outputs, and Href mapping."""

    collection: str
    mode: str
    source_hrefs: tuple[str, ...]
    href_map: Mapping[str, str]
    inputs: tuple[OperationInput, ...]
    outputs: list[OperationOutput]
    outcome: Outcome = Outcome.COPY
    source_md5sum: str | None = None
    files: list[FilePlan] = field(default_factory=list)

    @classmethod
    def from_files(
        cls,
        collection: str,
        mode: str,
        source_hrefs: Sequence[str],
        href_map: Mapping[str, str],
        files: Sequence[FilePlan],
    ) -> DataFileOperation:
        """Group physical copy records behind the logical Hrefs that caused them to be planned."""
        copied = list(files)
        inputs = tuple(OperationInput(file.src, file.stat) for file in copied)
        outputs = [OperationOutput(file.tgt) for file in copied if file.tgt is not None]
        outcome = (
            copied[0].outcome if copied and all(file.outcome == copied[0].outcome for file in copied) else Outcome.COPY
        )
        operation = cls(collection, mode, tuple(source_hrefs), href_map, inputs, outputs, outcome, files=copied)
        if len(copied) == 1:
            operation.source_md5sum = copied[0].src_md5sum
            if outputs:
                outputs[0].md5sum = copied[0].tgt_md5sum
                outputs[0].etag = copied[0].tgt_etag
        return operation

    @property
    def size(self) -> int:
        """Return the total source bytes consumed by the operation."""
        return sum(source.stat.size for source in self.inputs)

    @property
    def executable(self) -> bool:
        """Return whether the operation has work to perform."""
        return self.outcome in {Outcome.COPY, Outcome.PROCESS}

    def records(self) -> list[dict[str, Any]]:
        """Return one history record per physical file for a raw copy, else one record for the operation."""
        return [file.record() for file in self.files] if self.files else [self.record()]

    def record(self) -> dict[str, Any]:
        """Return a PLAN, COMPLETE, or ERR record, preserving the one-file copy shape."""
        primary_input = self.inputs[0] if self.inputs else None
        primary_output = self.outputs[0] if self.outputs else None
        target = primary_output.href if primary_output else None
        record = {
            "collection": self.collection,
            "outcome": self.outcome,
            "src_path": external(primary_input.href) if primary_input else None,
            "tgt_path": external(target) if target and self.outcome != Outcome.DROPPED else None,
            "src_md5sum": self.source_md5sum,
            "tgt_md5sum": primary_output.md5sum if primary_output else None,
            "src_etag": primary_input.stat.etag if primary_input else None,
            "tgt_etag": primary_output.etag if primary_output else None,
            "src_dt": primary_input.stat.dt if primary_input else "",
            "size": self.size,
        }
        if self.mode != "copy":
            record["mode"] = self.mode
        if len(self.inputs) > 1 or len(self.source_hrefs) > 1:
            record["src_paths"] = [external(source.href) for source in self.inputs]
            record["source_hrefs"] = [external(href) for href in self.source_hrefs]
        if len(self.outputs) > 1 or len(self.href_map) > 1:
            record["tgt_paths"] = [external(output.href) for output in self.outputs]
            record["href_map"] = {external(source): external(target) for source, target in self.href_map.items()}
        return record


@dataclass
class FilePlan:
    """A one-physical-file copy record retained for existing raw-copy callers."""

    src: str
    tgt: str | None
    outcome: Outcome
    stat: Stat
    collection: str
    src_md5sum: str | None = None
    tgt_md5sum: str | None = None
    tgt_etag: str | None = None

    def as_operation(self, mode: str = "copy") -> DataFileOperation:
        """Express this legacy one-file record as one logical data-file operation."""
        source_hrefs = (self.src,)
        href_map = {self.src: self.tgt} if self.tgt else {}
        outputs = [OperationOutput(self.tgt)] if self.tgt else []
        operation = DataFileOperation(
            self.collection,
            mode,
            source_hrefs,
            href_map,
            (OperationInput(self.src, self.stat),),
            outputs,
            self.outcome,
            self.src_md5sum,
            [self],
        )
        if outputs:
            outputs[0].md5sum = self.tgt_md5sum
            outputs[0].etag = self.tgt_etag
        return operation

    def record(self) -> dict[str, Any]:
        """Return the legacy JSON record for one physical source file."""
        return self.as_operation().record()
