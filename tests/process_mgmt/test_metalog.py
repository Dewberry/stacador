"""Check the catalog-wide lock and shared build, clear, and promote run records."""

import json
import logging
import os
import shutil
import signal
from importlib.metadata import version
from pathlib import Path

import pytest

from stacador.ops.cli import main
from stacador.process_mgmt.interrupts import RunInterrupted, handled_signals
from stacador.process_mgmt.metalog import OperationRun, RunBlockedError, RunLock, tool_info
from stacador.utils.store import Store

TESTS = Path(__file__).parents[1]
OLDER, NEWER = "20260101T000000Z.000", "20260101T000000Z.001"


def _catalog(tmp_path: Path, extra: str = "") -> Path:
    shutil.copytree(TESTS / "data/in/project-root/locations", tmp_path / "in/locations")
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text(
        "out_catalog_root: out\nout_catalog_root_file: catalog.json\nout_catalog_semver_pattern: 0.x\n"
        "out_stac_version: 1.1.0\nout_catalog_descriptors: {id: study, title: Study, description: A study}\n"
        "collection_solo_roots: [in/locations/]\n"
        "promotion:\n  - title: prod\n    out_root: tier\n    semver_pattern: 2.x\n" + extra,
        encoding="utf-8",
    )
    return catalog


def _lock(tmp_path: Path, run_id: str, interval: float = 0.0) -> RunLock:
    return RunLock(Store(), f"file://{tmp_path.as_posix()}/locks/", "build", run_id, {}, interval=interval)


def _write(lock: RunLock, run_id: str) -> Path:
    path = Path(lock.url("LOCK").removeprefix("file://").replace(lock.run_id, run_id))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}", encoding="utf-8")
    return path


def _operation_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str) -> OperationRun:
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path.as_uri()
    return OperationRun(Store(), operation, root + "/meta/", root + "/locks/", {}, dry_run=False, run_id=OLDER)


def test_the_tool_version_is_the_installed_package_version() -> None:
    """Take the version from package metadata, which setuptools fills from pyproject.toml."""
    assert tool_info() == {"name": "cdor", "package": "stacador", "version": version("stacador")}


def test_build_clear_and_promote_all_record_the_tool_version(tmp_path: Path) -> None:
    """Write COMPLETE records with the version for each operation, and leave no LOCK behind."""
    catalog = _catalog(tmp_path)
    assert main(["build", str(catalog), "--format", "json"]) == 0
    assert main(["clear", str(catalog), "--all", "--yes"]) == 0
    assert main(["build", str(catalog), "--format", "json"]) == 0
    assert main(["promote", str(catalog), "--tier", "prod"]) == 0

    for folder, operation in (("out", "build"), ("out", "clear"), ("tier", "promote")):
        records = sorted((tmp_path / folder / "metalog").glob(f"{operation}.*.COMPLETE.json"))
        assert records, operation
        assert json.loads(records[-1].read_text(encoding="utf-8"))["tool"] == tool_info()
    assert not list(tmp_path.rglob("*.LOCK.json"))


def test_a_dry_run_writes_no_records(tmp_path: Path) -> None:
    """Take no lock and write no records, as a promotion dry run does."""
    catalog = _catalog(tmp_path)
    assert main(["build", str(catalog), "--dryrun"]) == 0
    assert not (tmp_path / "out/metalog").exists()


@pytest.mark.parametrize(
    "command", [["build", "--format", "json"], ["clear", "--all", "--yes"], ["promote", "--tier", "prod"]]
)
def test_one_lock_blocks_every_operation_and_names_the_files(
    tmp_path: Path, command: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    """Refuse to run beside another operation's LOCK, and say which LOCK and BLOCKED files are involved."""
    catalog = _catalog(tmp_path)
    assert main(["build", str(catalog), "--format", "json"]) == 0
    lock = tmp_path / "out/metalog/clear.20200101T000000Z.000.LOCK.json"
    lock.write_text("{}", encoding="utf-8")

    assert main([command[0], str(catalog), *command[1:]]) == 1

    assert str(lock) in caplog.text
    assert list((tmp_path / "out/metalog").glob(f"{command[0]}.*.BLOCKED.json"))


def test_lock_root_moves_the_lock_out_of_the_output(tmp_path: Path) -> None:
    """Look for LOCK files in the configured folder instead of the default."""
    catalog = _catalog(tmp_path, "lock_root: shared-locks\n")
    lock = tmp_path / "shared-locks/promote.20200101T000000Z.000.LOCK.json"
    lock.parent.mkdir()
    lock.write_text("{}", encoding="utf-8")

    assert main(["build", str(catalog), "--format", "json"]) == 1
    assert list((tmp_path / "shared-locks").glob("build.*.BLOCKED.json"))

    lock.unlink()
    assert main(["build", str(catalog), "--format", "json"]) == 0
    assert list((tmp_path / "out/metalog").glob("build.*.COMPLETE.json"))


def test_the_older_run_keeps_the_lock_when_two_start_together(tmp_path: Path) -> None:
    """Back the newer run off, and let the older one go on, when each wrote its LOCK before seeing the other."""
    older, newer = _lock(tmp_path, OLDER), _lock(tmp_path, NEWER)
    older_file = _write(older, OLDER)

    real = newer._locks
    seen: list[int] = []
    newer._locks = lambda: [] if not seen and not seen.append(1) else real()  # type: ignore[method-assign]
    with pytest.raises(RunBlockedError, match="LOCK"):
        newer.acquire()
    assert not newer.held and not Path(newer.url("LOCK").removeprefix("file://")).exists()
    assert older_file.exists()
    assert Path(newer.url("BLOCKED").removeprefix("file://")).exists()

    newer_file = _write(newer, NEWER)
    real_older = older._locks
    first: list[int] = []
    older._locks = lambda: [] if not first and not first.append(1) else real_older()  # type: ignore[method-assign]
    older_file.unlink()
    older.acquire()
    assert older.held and newer_file.exists()


def test_a_check_stops_the_run_when_an_older_lock_appears_or_its_own_goes_missing(tmp_path: Path) -> None:
    """Name each status file, and ignore a younger run's LOCK, which will back off by itself."""
    run = _lock(tmp_path, NEWER)
    run.acquire()
    _write(run, "20270101T000000Z.000")
    run.check(force=True)

    older = _write(run, OLDER)
    with pytest.raises(RunBlockedError, match=OLDER):
        run.check(force=True)
    older.unlink()

    Path(run.url("LOCK").removeprefix("file://")).unlink()
    with pytest.raises(RunBlockedError, match="missing"):
        run.check(force=True)


def test_checks_list_the_lock_folder_at_most_once_per_interval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Let callers check at every collection without listing storage each time."""
    run = _lock(tmp_path, OLDER, interval=3600)
    run.acquire()
    calls: list[str] = []
    real = run.store.list_dir
    monkeypatch.setattr(run.store, "list_dir", lambda url: calls.append(url) or real(url))

    for _ in range(5):
        run.check()
    assert calls == []
    run.check(force=True)
    assert len(calls) == 1


def test_a_failed_run_writes_err_with_the_version_and_releases_its_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Replace the LOCK with an ERR record that names the error."""
    run = _operation_run(tmp_path, monkeypatch, "build")

    with pytest.raises(RuntimeError, match="boom"), run:
        run.acquire()
        raise RuntimeError("boom")

    record = json.loads((tmp_path / f"meta/build.{OLDER}.ERR.json").read_text(encoding="utf-8"))
    assert "boom" in record["err_msg"] and record["tool"] == tool_info()
    assert not list((tmp_path / "locks").glob("*.LOCK.json"))
    assert (tmp_path / f"meta/build.{OLDER}.LOG.log").is_file()


@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP", "SIGINT"])
def test_a_signal_writes_err_and_releases_the_lock_for_build_and_clear_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """End the run as a recorded failure, and put the earlier signal handlers back afterward."""
    run = _operation_run(tmp_path, monkeypatch, "clear")
    before = signal.getsignal(getattr(signal, name))

    with pytest.raises(RunInterrupted), handled_signals(logging.getLogger("stacador.test")), run:
        run.acquire()
        os.kill(os.getpid(), getattr(signal, name))

    record = json.loads((tmp_path / f"meta/clear.{OLDER}.ERR.json").read_text(encoding="utf-8"))
    assert "RunInterrupted" in record["err_msg"]
    assert not list((tmp_path / "locks").glob("*.LOCK.json"))
    assert signal.getsignal(getattr(signal, name)) == before
