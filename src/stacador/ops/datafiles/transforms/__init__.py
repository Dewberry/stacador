"""Registered policies for configurable promotion data-file operations."""

import threading
from collections.abc import Callable, Mapping, Sequence

from stacador.ops.datafiles.operations import DataFileOperation, FilePlan
from stacador.ops.datafiles.transforms.copy import execute as execute_copy
from stacador.ops.datafiles.transforms.copy import plan as plan_copy
from stacador.utils.store import Store

COPY_MODE = "copy"
Planner = Callable[[str, str, Sequence[str], Mapping[str, str], Sequence[FilePlan]], DataFileOperation]
Executor = Callable[[DataFileOperation, Store, threading.Event], None]
_PLANNERS: Mapping[str, Planner] = {COPY_MODE: plan_copy}
_EXECUTORS: Mapping[str, Executor] = {COPY_MODE: execute_copy}
AVAILABLE_MODES = tuple(_EXECUTORS)


def require_mode(value: str) -> str:
    """Validate a configured promotion mode and return it unchanged."""
    if value not in AVAILABLE_MODES:
        raise ValueError(f"mode must be one of {', '.join(AVAILABLE_MODES)}")
    return value


def plan(
    mode: str,
    collection: str,
    source_hrefs: Sequence[str],
    href_map: Mapping[str, str],
    files: Sequence[FilePlan],
) -> DataFileOperation:
    """Build one operation with the planner registered for its mode."""
    return _PLANNERS[require_mode(mode)](collection, mode, source_hrefs, href_map, files)


def execute(operation: DataFileOperation, store: Store, cancel: threading.Event) -> None:
    """Run one operation with the adapter registered for its mode."""
    _EXECUTORS[require_mode(operation.mode)](operation, store, cancel)
