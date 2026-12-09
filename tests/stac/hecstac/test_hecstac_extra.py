"""Check the optional HEC-STAC adapter when its extra is installed."""

from importlib import import_module
from importlib.util import find_spec
from pathlib import Path

import pytest

from stacador.stac.hecstac import builder

try:
    HECSTAC_AVAILABLE = find_spec("hecstac.ras.item") is not None
except ModuleNotFoundError:
    HECSTAC_AVAILABLE = False


@pytest.mark.skipif(not HECSTAC_AVAILABLE, reason="the optional HEC-STAC extra is not installed")
def test_hecstac_adapter_preserves_source_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Forward remote HEC-RAS files and retain files HEC-STAC omits."""
    calls: list[dict[str, object]] = []

    class FakeRasModel:
        @classmethod
        def from_prj(cls, **kwargs: object) -> "FakeRasModel":
            calls.append(kwargs)
            return cls()

        def to_dict(self) -> dict[str, object]:
            return {
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]],
                },
                "bbox": [0, 0, 1, 1],
                "properties": {"title": "Run title"},
                "links": [],
                "assets": {},
            }

    hecstac_item = import_module("hecstac.ras.item")
    monkeypatch.setattr(hecstac_item, "RASModelItem", FakeRasModel)
    root = tmp_path / "models"
    remote = {
        (root / "run/model.prj").resolve(): "s3://bucket/run/model.prj",
        (root / "run/plan.p01").resolve(): "s3://bucket/run/plan.p01",
    }
    item = builder.create_hec_ras_item(
        "models", root, "run", "run/model.prj", "auto", "data", ("run/model.prj", "run/plan.p01"), remote
    )

    assert calls[0]["assets"] == list(remote.values())
    assert {asset.href for asset in item.assets.values()} == set(remote.values())
    assert {warning["path"] for warning in item.hecstac_warnings} == {"run/model.prj", "run/plan.p01"}
    assert item.geometry is None
    assert item.properties["title"] == "Run title (run/model.prj)"
    assert item.collection_id == "models"
