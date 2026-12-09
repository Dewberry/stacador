"""Where a build keeps its inputs and outputs while it runs: the local folders themselves, or a temporary copy of S3."""

from collections.abc import Mapping
from contextlib import AbstractContextManager, nullcontext
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

import rasterio
from botocore.client import BaseClient

from stacador.ops.build.collection_assembly import publishable_collections
from stacador.ops.build.outputs import OutputFolders
from stacador.ops.build.plan import CatalogPlan
from stacador.ops.build.reports import CollectionSummary
from stacador.ops.build.s3_output import S3Outputs, unselected_prebuilt_dependencies
from stacador.ops.configs.catalog import CatalogConfig, Location
from stacador.ops.configs.selection import Selection, narrow
from stacador.ops.provenance import rewrite_source_hrefs
from stacador.ops.staging_source import stage_catalog
from stacador.utils.s3 import aws_profile


class Staging:
    """The storage a build runs against. This base class stages nothing, which is right for local folders.

    `Build` calls the hooks in this order: `planning_environment` around planning, `restore_sources`,
    `fetch_outputs`, `publish` after writing, then `finish`. `abort` runs instead of the rest on failure.

    Attributes:
        catalog: The catalog as configured, which names where results are published.
        planning_catalog: The catalog the planner reads. It differs from `catalog` when inputs are staged.
        remote_sources: Staged local files mapped to the `s3://` objects they were copied from.
        protected_sources: Prebuilt sources outside the selection that the build must not overwrite.
        preserve_catalog_links: Keep the output catalog's links to Collections that were not selected.
    """

    def __init__(self, catalog: CatalogConfig) -> None:
        """Plan and write straight to the folders the catalog names."""
        self.catalog = catalog
        self.planning_catalog = catalog
        self.remote_sources: Mapping[Path, str] = {}
        self.protected_sources: set[str] = set()
        self.preserve_catalog_links = False

    def planning_environment(self) -> AbstractContextManager[object]:
        """Return the context the planner runs inside."""
        return nullcontext()

    def restore_sources(self, plan: CatalogPlan) -> None:
        """Point the planned metadata back at the original inputs, after planning."""

    def fetch_outputs(self, full_plan: CatalogPlan) -> None:
        """Bring the existing outputs of the planned Collections to where the build writes."""

    def publish(self, summaries: list[CollectionSummary], generated: set[Path]) -> None:
        """Send what the build wrote to its final location."""

    def finish(self, plan: CatalogPlan) -> CatalogPlan:
        """Return the plan the caller gets."""
        return plan

    def abort(self) -> None:
        """Release anything held, after a failure."""


class S3Staging(Staging):
    """Copy the S3 inputs a build needs into a temporary workspace, and upload what it writes.

    The workspace is kept alive by the plan that `finish` returns, and removed when that plan is dropped.
    """

    def __init__(self, catalog: CatalogConfig, selection: Selection | None, client: BaseClient) -> None:
        """Stage the selected roots, and give an S3 output a local folder to be written into.

        Args:
            catalog: The catalog as configured.
            selection: The root or group being built, or None for everything.
            client: A boto3 S3 client.
        """
        super().__init__(catalog)
        self.client = client
        self.workspace = TemporaryDirectory(prefix="stacador-s3-")
        try:
            selected = narrow(catalog, selection)
            if selected is not catalog:
                self.protected_sources = unselected_prebuilt_dependencies(catalog, selected, client)
            self.planning_catalog, self.remote_sources, self.staged_output = stage_catalog(
                selected, Path(self.workspace.name), client
            )
            self.preserve_catalog_links = selected is not catalog
            self.outputs = (
                S3Outputs(client, catalog.output, self.staged_output) if self.staged_output is not None else None
            )
        except Exception:
            self.workspace.cleanup()
            raise

    def planning_environment(self) -> AbstractContextManager[object]:
        """Return GDAL options that read S3 with the profile in CDOR_AWS_PROFILE, when it is set."""
        options = {}
        if profile := aws_profile():
            options["AWS_PROFILE"] = profile
        return rasterio.Env(**options)

    def restore_sources(self, plan: CatalogPlan) -> None:
        """Replace staged file references with the `s3://` objects they were copied from."""
        rewrite_source_hrefs(plan, self.remote_sources)

    def fetch_outputs(self, full_plan: CatalogPlan) -> None:
        """Download the existing Collection files an S3 output already holds for the planned Collections."""
        if self.outputs is None:
            return
        catalog = self.catalog
        self.outputs.fetch(
            _output_folders(full_plan, self.outputs.local, catalog.output, catalog.out_catalog_root_file),
            catalog.out_catalog_root_file,
        )

    def publish(self, summaries: list[CollectionSummary], generated: set[Path]) -> None:
        """Upload the generated files to an S3 output and point the parent Collections at the new versions."""
        if not self.catalog.output.is_s3:
            return
        if self.outputs is None:
            raise RuntimeError("S3 output workspace was not created")
        self.outputs.publish(
            [entry.collection_path for entry in summaries], generated, self.catalog.out_catalog_root_file
        )

    def finish(self, plan: CatalogPlan) -> CatalogPlan:
        """Return the plan with the configured catalog restored, holding the workspace open."""
        return replace(plan, catalog=self.catalog, workspace=self.workspace)

    def abort(self) -> None:
        """Remove the workspace."""
        self.workspace.cleanup()


def _output_folders(plan: CatalogPlan, output_root: Path, published_output: Location, root_file: str) -> set[Path]:
    """Return the output folders a build reads: each collection's own, every ancestor, and the root file's folder."""
    folders: set[Path] = {Path("."), Path(root_file).parent}
    outputs = OutputFolders(output_root, published_output, overwrite_current=False)
    for collection in publishable_collections(plan.collections):
        directory = outputs.directory(collection).relative_to(output_root)
        folders.update({directory, *directory.parents})
    return folders
