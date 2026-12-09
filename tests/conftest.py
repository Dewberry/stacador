"""Shared pytest options, expected-output comparison, and the in-memory S3 fake."""

import hashlib
import io
import json
import posixpath
import re
import shutil
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError

DATA = Path(__file__).parent / "data"
ACTUAL = DATA / "out_actual"
EXPECTED = DATA / "out_expected"
BUCKET = "memory-bucket"
VOLATILE = re.compile(r'"(src_dt|signature|stacador:signature)": "[^"]*"')
TOOL_VERSION = re.compile(r'("package": "stacador",\s*"version": )"[^"]*"')
PENDING_EXPECTED: dict[str, dict[str, str]] = {}
GEO_KEYS = {"bbox", "coordinates"}


def normalize_geometry(value: object, *, geographic: bool = False) -> object:
    """Round geographic values so golden files do not depend on GDAL and PROJ precision."""
    if isinstance(value, dict):
        return {key: normalize_geometry(item, geographic=key in GEO_KEYS or geographic) for key, item in value.items()}
    if isinstance(value, list):
        return [normalize_geometry(item, geographic=geographic) for item in value]
    return round(value, 12) if geographic and isinstance(value, float) else value


@pytest.fixture
def catalog_file(tmp_path: Path) -> Path:
    """Copy the example project so its outputs land in the scratch folder."""
    return shutil.copytree(DATA / "in/project-root", tmp_path / "in/project-root") / "catalog.yaml"


def pytest_addoption(parser: pytest.Parser) -> None:
    """Let developers refresh tests/data/out_expected from the actual output."""
    parser.addoption(
        "--update-expected",
        action="store_true",
        help="Overwrite tests/data/out_expected with the actual output before comparing",
    )


def _compare(name: str, actual_root: Path, roots: dict[str, str], update: bool) -> None:
    """Compare an output tree, or stage it for a transaction after a successful pytest session.

    Normalization policy:
    - Replace local and S3 project roots with ``{project}``.
    - Resolve absolute source and output HREFs to the relative HREF written by local output.
    - Convert relative YAML config locations to resolved project paths in ``catalog_config`` records.
    - Replace signatures, source dates, and installed tool versions with stable placeholders.
    - Clear S3-only ETags after file bytes and copy outcomes remain represented in the metalog.
    - Normalize S3 missing-target wording and trailing slashes on promotion ``tmp_dir`` records.
    - Exclude run logs and copied promotion inputs. Their hash, size, path, and outcome stay in COMPLETE records.
    """

    def normalize_catalog_config(value: object) -> object:
        if not isinstance(value, dict):
            return value
        document = dict(value)
        for key in ("out_catalog_root",):
            if isinstance(document.get(key), str) and document[key].startswith("../../"):
                document[key] = "{project}/" + document[key].removeprefix("../../")
        if isinstance(document.get("collection_solo_roots"), list):
            document["collection_solo_roots"] = [
                normalize_source_root(root) for root in document["collection_solo_roots"]
            ]
        if isinstance(document.get("collection_groups"), list):
            document["collection_groups"] = [
                {**group, "roots": [normalize_source_root(root) for root in group["roots"]]}
                for group in document["collection_groups"]
            ]
        if isinstance(document.get("promotion"), list):
            document["promotion"] = [
                {
                    **tier,
                    "out_root": (
                        "{project}/" + tier["out_root"].removeprefix("../../")
                        if tier.get("out_root", "").startswith("../../")
                        else tier.get("out_root")
                    ),
                }
                for tier in document["promotion"]
            ]
        return document

    def normalize_source_root(value: object) -> object:
        if not isinstance(value, str) or value.startswith("{project}/"):
            return value
        return f"{{project}}/in/project-root/{value.rstrip('/')}"

    def normalize_hrefs(value: object, parent: str) -> object:
        if isinstance(value, dict):
            return {
                key: (
                    normalize_catalog_config(item)
                    if key == "catalog_config"
                    else (
                        item.rstrip("/")
                        if key == "tmp_dir" and isinstance(item, str)
                        else (
                            None
                            if key in {"src_etag", "tgt_etag"}
                            else (
                                posixpath.relpath(item.removeprefix("{project}/"), f"out_actual/{parent}")
                                if key == "href"
                                and isinstance(item, str)
                                and item.startswith("{project}/in/project-root/")
                                else (
                                    posixpath.relpath(item.removeprefix("{project}/out_actual/"), parent)
                                    if key == "href"
                                    and isinstance(item, str)
                                    and item.startswith("{project}/out_actual/")
                                    else normalize_hrefs(item, parent)
                                )
                            )
                        )
                    )
                )
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [normalize_hrefs(item, parent) for item in value]
        return value

    def normalized(path: Path) -> str:
        text = path.read_text(encoding="utf-8")
        for root, placeholder in roots.items():
            text = text.replace(root, placeholder)
        if path.suffix == ".json":
            parent = path.relative_to(actual_root).parent.as_posix()
            text = json.dumps(normalize_geometry(normalize_hrefs(json.loads(text), parent)), indent=2) + "\n"
        return VOLATILE.sub(
            lambda match: f'"{match.group(1)}": "{{{match.group(1)}}}"', TOOL_VERSION.sub(r'\1"{tool_version}"', text)
        )

    expected_root = EXPECTED / name
    # Promotion LOG files vary per run, and copied data files are covered by the md5s in COMPLETE.
    actual = {
        relative: normalized(path)
        for path in sorted(actual_root.rglob("*"))
        if path.is_file()
        and not (relative := path.relative_to(actual_root).as_posix()).endswith(".log")
        and not relative.startswith(("in/", "promote/in/", "promote-prod/in/"))
    }
    if update:
        if staged := PENDING_EXPECTED.get(name):
            assert actual == staged, f"{name} differs between update-expected backends"
        else:
            PENDING_EXPECTED[name] = actual
        return
    expected = {
        path.relative_to(expected_root).as_posix(): (
            json.dumps(normalize_geometry(json.loads(path.read_text(encoding="utf-8"))), indent=2) + "\n"
            if path.suffix == ".json"
            else path.read_text(encoding="utf-8")
        )
        for path in sorted(expected_root.rglob("*"))
        if path.is_file()
    }
    assert sorted(actual) == sorted(expected)
    for relative, text in actual.items():
        assert text == expected[relative], f"{name}/{relative} differs. Rerun with --update-expected and check git diff"


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Write staged expected trees only after the entire test session succeeds."""
    if not session.config.getoption("--update-expected"):
        return
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if exitstatus != 0:
        if reporter is not None:
            reporter.write_line("Expected output not updated because the test run failed.", yellow=True)
        return

    for name, actual in sorted(PENDING_EXPECTED.items()):
        expected_root = EXPECTED / name
        expected = {
            path.relative_to(expected_root).as_posix(): (
                json.dumps(normalize_geometry(json.loads(path.read_text(encoding="utf-8"))), indent=2) + "\n"
                if path.suffix == ".json"
                else path.read_text(encoding="utf-8")
            )
            for path in sorted(expected_root.rglob("*"))
            if path.is_file()
        }
        added = sorted(actual.keys() - expected.keys())
        removed = sorted(expected.keys() - actual.keys())
        changed = sorted(path for path in actual.keys() & expected.keys() if actual[path] != expected[path])
        if added or removed or changed:
            shutil.rmtree(expected_root, ignore_errors=True)
            for relative, text in actual.items():
                (expected_root / relative).parent.mkdir(parents=True, exist_ok=True)
                (expected_root / relative).write_text(text, encoding="utf-8")
        if reporter is not None:
            reporter.write_line(
                f"Updated expected/{name}: {len(added)} added, {len(removed)} removed, {len(changed)} changed",
                green=True,
            )
            grouped = Counter(path.partition("/")[0] for path in (*added, *removed, *changed))
            for root, count in sorted(grouped.items()):
                reporter.write_line(f"  {root}: {count}", cyan=True)


LAST_MODIFIED = datetime(2026, 1, 1, tzinfo=timezone.utc)


class MemoryS3:
    """Hold S3 objects in memory and answer the boto3 S3 client calls stacador makes."""

    def __init__(self, objects: dict[tuple[str, str], bytes]) -> None:
        """Initialize the remote object map."""
        self.objects = dict(objects)
        self.metadata: dict[tuple[str, str], dict[str, str]] = {}

    def _record(self, bucket: str, key: str, if_match: str | None = None) -> dict[str, Any]:
        """Describe one object like a listing or head response, checking an optional ETag condition."""
        if (bucket, key) not in self.objects:
            raise ClientError({"Error": {"Code": "404", "Message": "Not Found"}}, "HeadObject")
        content = self.objects[(bucket, key)]
        etag = hashlib.sha256(content).hexdigest()
        if if_match is not None:
            assert etag == if_match.strip('"')
        return {
            "Key": key,
            "ETag": etag,
            "Size": len(content),
            "ContentLength": len(content),
            "LastModified": LAST_MODIFIED,
            "Metadata": self.metadata.get((bucket, key), {}),
        }

    def get_paginator(self, operation_name: str) -> "MemoryS3":
        """Return this fake, which also paginates object listings."""
        assert operation_name == "list_objects_v2"
        return self

    def paginate(self, *, Bucket: str, Prefix: str, Delimiter: str | None = None) -> list[dict[str, Any]]:
        """Return every listing in one page."""
        return [self.list_objects_v2(Bucket=Bucket, Prefix=Prefix, Delimiter=Delimiter)]

    def list_objects_v2(
        self, *, Bucket: str, Prefix: str, MaxKeys: int | None = None, Delimiter: str | None = None
    ) -> dict[str, Any]:
        """List objects under a prefix, only directly inside it when a delimiter is given."""
        keys = sorted(
            key
            for bucket, key in self.objects
            if bucket == Bucket and key.startswith(Prefix) and not (Delimiter and Delimiter in key[len(Prefix) :])
        )[:MaxKeys]
        return {"Contents": [self._record(Bucket, key) for key in keys]} if keys else {}

    def head_object(self, *, Bucket: str, Key: str, IfMatch: str | None = None) -> dict[str, Any]:
        """Return an object's size, ETag, and metadata."""
        return self._record(Bucket, Key, IfMatch)

    def get_object(
        self, *, Bucket: str, Key: str, IfMatch: str | None = None, Range: str | None = None
    ) -> dict[str, Any]:
        """Return an object, or a byte range of it, and its current test ETag."""
        etag = self._record(Bucket, Key, IfMatch)["ETag"]
        content = self.objects[(Bucket, Key)]
        if Range is not None:
            start, end = (int(value) for value in Range.removeprefix("bytes=").split("-"))
            content = content[start : end + 1]
        return {"Body": io.BytesIO(content), "ETag": etag}

    def put_object(
        self,
        *,
        Bucket: str,
        Key: str,
        Body: bytes,
        IfMatch: str | None = None,
        IfNoneMatch: str | None = None,
        ContentType: str | None = None,
    ) -> dict[str, str]:
        """Write an object if its ETag still matches, or only if it is new."""
        if IfMatch is not None:
            self._record(Bucket, Key, IfMatch)
        if IfNoneMatch is not None:
            assert IfNoneMatch == "*" and (Bucket, Key) not in self.objects
        self.objects[(Bucket, Key)] = Body
        return {"ETag": hashlib.sha256(Body).hexdigest()}

    def delete_object(self, *, Bucket: str, Key: str, IfMatch: str | None = None) -> dict[str, Any]:
        """Delete an object if its ETag has not changed."""
        self._record(Bucket, Key, IfMatch)
        del self.objects[(Bucket, Key)]
        return {}

    def copy(self, CopySource: dict[str, str], Bucket: str, Key: str, ExtraArgs: dict[str, Any] | None = None) -> None:
        """Copy an object, replacing its metadata when asked."""
        extra = ExtraArgs or {}
        source = (CopySource["Bucket"], CopySource["Key"])
        self._record(*source, extra.get("CopySourceIfMatch"))
        self.objects[(Bucket, Key)] = self.objects[source]
        self.metadata[(Bucket, Key)] = extra.get("Metadata", self.metadata.get(source, {}))

    def upload_file(self, Filename: str, Bucket: str, Key: str, ExtraArgs: dict[str, Any] | None = None) -> None:
        """Store a local file's bytes and metadata."""
        self.objects[(Bucket, Key)] = Path(Filename).read_bytes()
        self.metadata[(Bucket, Key)] = (ExtraArgs or {}).get("Metadata", {})

    def download_file(self, Bucket: str, Key: str, Filename: str) -> None:
        """Write an object's bytes to a local file."""
        Path(Filename).write_bytes(self.objects[(Bucket, Key)])
