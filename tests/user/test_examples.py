"""Run each documented example against a scratch project copy."""

import logging
import runpy
from pathlib import Path
from typing import Any

import pytest

from stacador import build_catalog

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


def _main(name: str) -> Any:  # noqa: ANN401
    return runpy.run_path(str(EXAMPLES / f"{name}.py"))["main"]


def test_example_default_catalog_paths_exist() -> None:
    """Keep each example's no-argument catalog path runnable from the repository root."""
    for name in ("build_catalog", "clear_catalog", "promote_catalog"):
        namespace = runpy.run_path(str(EXAMPLES / f"{name}.py"))
        assert Path(namespace["CATALOG_FILE"]).is_file()


def test_build_example_runs(catalog_file: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Build the project and log the result."""
    caplog.set_level(logging.INFO, logger="stacador.build")
    _main("build_catalog")(catalog_file)

    assert "Wrote" in caplog.text
    assert (tmp_path / "out_actual" / "build" / "catalog.json").is_file()


@pytest.mark.parametrize(
    ("name", "logger"),
    [("clear_catalog", "stacador.clear"), ("promote_catalog", "stacador.promote")],
)
def test_examples_that_need_a_built_catalog_run(
    name: str, logger: str, catalog_file: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Build first, as the scripts expect, then run the script and check it logged its result."""
    build_catalog(catalog_file, output_format="json")
    caplog.set_level(logging.INFO, logger=logger)

    _main(name)(catalog_file)

    assert any(record.name == logger for record in caplog.records)
