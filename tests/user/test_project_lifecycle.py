"""Exercise one realistic project lifecycle through the public CLI and compare its final output tree."""

import shutil
from pathlib import Path

import pytest
from conftest import ACTUAL, BUCKET, DATA, MemoryS3, _compare

from stacador.ops.cli import main
from stacador.ops.promote import run as promote_run
from stacador.process_mgmt import metalog
from stacador.utils import gis
from stacador.utils import s3 as s3_utils

PROJECT = DATA / "in/project-root"


def _command(catalog: Path | str, *arguments: str) -> None:
    """Run one cdor command and stop the scenario immediately if it fails."""
    assert main([arguments[0], str(catalog), *arguments[1:]]) == 0


def _versions(output: Path, pattern: str) -> list[str]:
    """Return the published versions matching a catalog-relative glob."""
    return sorted(path.name for path in (output / pattern).parent.glob((output / pattern).name))


@pytest.mark.parametrize("backend", ["local", "s3"])
def test_project_lifecycle(
    backend: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """Build, change, clear, rebuild, and promote one project through both configured tiers."""
    project = tmp_path / "in/project-root"
    shutil.copytree(PROJECT, project, ignore=shutil.ignore_patterns("*.aux.xml"))
    client: MemoryS3 | None = None
    if backend == "local":
        catalog: Path | str = project / "catalog.yaml"
        roots = {
            tmp_path.as_uri(): "{project}",
            str(tmp_path): "{project}",
        }
    else:
        client = MemoryS3(
            {
                (BUCKET, path.relative_to(tmp_path).as_posix()): path.read_bytes()
                for path in project.rglob("*")
                if path.is_file()
            }
        )
        monkeypatch.setattr(s3_utils, "create_s3_client", lambda profile_name=None: client)
        gdal_source = gis._gdal_source
        monkeypatch.setattr(
            gis, "_gdal_source", lambda source: gdal_source(str(source).replace(f"s3://{BUCKET}", str(tmp_path)))
        )
        catalog = f"s3://{BUCKET}/in/project-root/catalog.yaml"
        roots = {
            f"s3://{BUCKET}": "{project}",
            "S3 target not found": "Target not found",
        }

    run_number = iter(range(1, 20))

    def next_timestamp(_moment: object) -> str:
        return f"20260101T0000{next(run_number):02d}Z.000"

    def add_source(path: str, content: str) -> None:
        source = project / path
        source.write_text(content, encoding="utf-8")
        if client is not None:
            client.objects[(BUCKET, source.relative_to(tmp_path).as_posix())] = content.encode()

    monkeypatch.setattr(metalog, "timestamp", next_timestamp)
    monkeypatch.setattr(promote_run, "timestamp", next_timestamp)

    _command(catalog, "build", "--format", "json")
    _command(catalog, "build", "--format", "json")
    if backend == "local":
        assert _versions(tmp_path / "out_actual", "build/catalog-v*.json") == ["catalog-v0.1.json"]

    add_source("locations/v1/lifecycle-notes.txt", "first lifecycle change\n")
    _command(catalog, "build", "--format", "json")
    if backend == "local":
        assert _versions(tmp_path / "out_actual", "build/catalog-v*.json") == [
            "catalog-v0.1.json",
            "catalog-v0.2.json",
        ]

    _command(catalog, "clear", "--collection", "locations/", "--yes")
    add_source("locations/v1/rebuilt-notes.txt", "rebuilt after clear\n")
    _command(catalog, "build", "--format", "json")

    _command(catalog, "promote", "--tier", "test")
    add_source("surfaces/ground-elevation/v1/lifecycle-notes.txt", "second lifecycle change\n")
    _command(catalog, "build", "--format", "json")
    _command(catalog, "promote", "--tier", "test")
    _command(catalog, "promote", "--tier", "test")
    _command(catalog, "promote", "--tier", "prod")

    actual = ACTUAL / "project-lifecycle" / backend
    shutil.rmtree(actual, ignore_errors=True)
    if client is None:
        shutil.copytree(tmp_path / "out_actual", actual)
    else:
        actual.mkdir(parents=True)
        for (_bucket, key), content in client.objects.items():
            if key.startswith("out_actual/"):
                destination = actual / key.removeprefix("out_actual/")
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(content)
    update = bool(request.config.getoption("--update-expected"))
    _compare("project-lifecycle", actual, roots, update)
