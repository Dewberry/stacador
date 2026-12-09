# `promote`

> [!CAUTION]
> Promotion `metalog` records are operational state, not just logs. `promote` uses them to retry partial work and determine which catalog versions have already been used. Do not delete or edit them without understanding their effect on reruns and versioning.

`cdor promote` copies a catalog into the next tier. It records runs under the tier's `out_root/metalog/` as `promote.<run_id>.<KIND>`. Run IDs are UTC timestamps such as `20260101T000000Z.000`.

A tier's `mode` defaults to `copy`. A mode is a data-file policy. A tier title is only a label. Only registered modes are accepted.

> [!NOTE]
> `copy` is currently the only promotion mode. Future modes should add a planner and executor alongside `datafiles/transforms/copy.py`, register them in `datafiles/transforms/__init__.py`, and represent grouped inputs and outputs with `DataFileOperation` in `datafiles/operations.py`. `_Promotion` in `ops/promote/run.py` dispatches the planned operation.

- `promote` mirrors the source layout and copies tracked files only. `collection.csv`, `collection-config.yaml`, and `item.csv` are never copied. Other untracked source files appear in the Dropped Assets Item.
- Missing assets and links are recorded in reports. A later rerun picks up a repaired source.
- Changed Collections and required parents get the run's version. Unchanged Collections keep theirs. No changes means no new catalog version.
- Runs write `PLAN`, `COMPLETE`, `ERR`, and `LOG` under `out_root/metalog/`. `LOCK` and `BLOCKED` use the catalog-wide `lock_root`, which serializes `build`, `clear`, and every `promote` tier. See the [FAQ](faq.md).
- Different target bytes stop `promote` unless replacement is intentional and `--allow-data-overwrite` is supplied.

Example `promote` tiers are in [catalog.yaml](../tests/data/in/project-root/catalog.yaml) and [configuration.md](configuration.md#catalog-level-config-catalogyaml).

## Run files

| File | Location | Holds |
| --- | --- | --- |
| `LOCK` | `lock_root` | Command, arguments, temporary folder, catalog config |
| `PLAN` | Tier `metalog/` | Version, summary, and file plan |
| `COMPLETE` | Tier `metalog/` | Plan summary and per-Collection state |
| `ERR` | Tier `metalog/` | Error, traceback, stage, and partial files |
| `BLOCKED` | `lock_root` | Blocking lock paths |
| `LOG` | Tier `metalog/` | Full text log |

A `--dryrun` writes none of these and takes no lock. It still rewrites and checks the metadata, so it stops with an error when a promoted Href would point at nothing.

### Data-file records

The `files` array in `PLAN`, `plan.files` in `COMPLETE`, and `partial_files` in `ERR` use one record per physical file for the `copy` mode. A registered transform that consumes multiple source files or produces multiple target files uses one operation record instead.

| Key | Meaning |
| --- | --- |
| `collection` | Collection that caused the operation to be planned |
| `outcome` | `copy`, `process`, `unchanged`, `already-present`, `dropped`, or `missing-source` |
| `src_path` | Primary source file. This is `null` for an operation with no physical input. |
| `tgt_path` | Primary target file. This is `null` when there is no target, including `dropped` records. |
| `src_md5sum` | Source digest. This is populated when bytes are compared or copied and can be `null` during planning or for files not copied. |
| `tgt_md5sum` | Target digest. It equals `src_md5sum` after a copy and can be `null` before copying or when there is no target. |
| `src_etag` | Source S3 ETag, or `null` for local files and backends without ETags |
| `tgt_etag` | Target S3 ETag after a copy or lookup, or `null` for local files and backends without ETags |
| `src_dt` | Source last-modified time in basic UTC form |
| `size` | Total source bytes represented by the record |

The following keys appear only when one record represents an operation broader than a single raw copy:

| Key | Meaning |
| --- | --- |
| `mode` | Registered transform mode. It is omitted for the default `copy` mode. |
| `src_paths` | All physical source files used by the operation |
| `source_hrefs` | Logical source Hrefs that caused those physical files to be selected |
| `tgt_paths` | All physical target files produced by the operation |
| `href_map` | Mapping from each logical source Href to its rewritten target Href |

`PLAN` records are written before data work starts, so digest and target ETag fields can initially be `null`. `COMPLETE` contains the records after copy or processing updates, and `ERR.partial_files` captures whatever state was known when the run failed. `COMPLETE.plan.carried_files` holds earlier successful records for unchanged Collections and remains part of the state used by later runs.

## How the lock works

One catalog-wide lock serializes `build`, `clear`, and all `promote` tiers. `lock_root` defaults to `<out_catalog_root>/metalog/`.

The run writes `LOCK`, relists because S3 has no atomic lock primitive, and yields to an older run ID if two runs raced. It checks again during work and before publish. A finished run writes `COMPLETE` or `ERR`, then releases the lock. See [FAQ: lock recovery](faq.md#the-run-seems-stuck-what-should-i-check).

## Versions and the next run

- `promote` writes rewritten Collections and Items, then `catalog-vX.Y.json`, then the staged stable `catalog.json`, then `COMPLETE`.
- Unchanged runs write `COMPLETE` with `version: null` and leave the stable catalog alone.
- New versioned documents point to one predecessor. `build` and `promote` do not rewrite published versioned documents. `clear` restarts a selected Collection at `0.1` without a predecessor.
- Files named `catalog-v.1.3.json`, `collection-v.0.2.json`, and `<id>-v0.2-broken-hrefs.csv` are read as well. `build`, `clear`, and `promote` write only `catalog-v1.3.json`, `collection-v0.2.json`, and `<id>-v0.2.broken-hrefs.csv`.
- The next version is one past the highest version found in `COMPLETE`, `ERR`, or published files. A failed run consumes that version.
- The next run reads the newest `COMPLETE`. Matching files are unchanged. Missing or changed files are retried. A failed run leaves copied state in place.
- Validation runs before copying and before publishing. Fatal problems stop the run and are reported together unless `valid_failfast` is enabled.
- `promote` is idempotent. It republishes changed or removed Collections and required parents. Unchanged runs publish no new version.

## Custom S3 object metadata

When `promote` writes a data file to an S3 target, it sets two S3 user-metadata keys. A local-to-S3 transfer sets them during upload. An S3-to-S3 transfer uses `MetadataDirective=REPLACE`, so the target receives these values instead of inheriting the source object's complete user metadata:

| S3 user-metadata key | HTTP header | Value |
| --- | --- | --- |
| `md5sum` | `x-amz-meta-md5sum` | Base64-encoded MD5 of the file's bytes, without trailing `=` padding |
| `src_dt` | `x-amz-meta-src_dt` | Source last-modified time in basic UTC form, truncated to the second |

Later runs read `md5sum` from S3 object metadata to compare content without downloading the object. When source or target `md5sum` metadata is absent, `promote` hashes the corresponding bytes. Matching files become `already-present`. Different bytes stop the run unless `--allow-data-overwrite` is explicit.

These keys are added to promoted data objects. They are distinct from the STAC JSON metadata and from the run records in `metalog/`.

`--workers` defaults to 8. It limits concurrent file operations, not total S3 transfer threads. Large S3-to-S3 copies can also use boto3 multipart concurrency, so 8 workers may open more than 8 S3 connections. The first failure or signal cancels queued work. In-flight work stops at its next chunk. Completed copies remain and are reused on retry.
