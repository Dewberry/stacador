# FAQ

## How do I check a run?

The terminal prints a `Summary of Operation` with `completed`, `validated`, or `failed` status.

Real runs also write records to `metalog/`. `build` and `clear` use `<out_catalog_root>/metalog/`. `promote` uses the target tier's `metalog/`. Record names follow `<operation>.<run_id>.<KIND>`. Every JSON record includes the `cdor` version.

| File | Meaning |
| --- | --- |
| `LOCK` | Owns the catalog lock |
| `PLAN` | Planned Collections, version, and file operations |
| `COMPLETE` | Finished normally. For `promote`, `version: null` means unchanged. |
| `ERR` | Error, traceback, and partial state |
| `BLOCKED` | Another run holds the lock |
| `LOG` | Full run log |

`LOCK` and `BLOCKED` use `lock_root`, which defaults to `<out_catalog_root>/metalog/`. The lock covers `build`, `clear`, and every `promote` tier. Commands check it between Collections, at most every 30 seconds, and before publishing. If two runs start together, the older run ID wins. A blocked run lists the existing `LOCK` files and its new `BLOCKED` file.

## What race conditions exist?

The catalog lock prevents `build`, `clear`, and `promote` tiers from running at the same time. S3 has no atomic lock, so the command relists after writing `LOCK`. Storage tokens still protect conditional writes.

The lock cannot control external edits. Keep inputs, `catalog.yaml`, and destinations unchanged during a run. After a conflict, make the input stable and rerun.

## What happens if a run is interrupted?

All catalog commands handle `SIGINT`, `SIGTERM`, and `SIGHUP`. The first signal starts cleanup and schedules a hard exit after 8 seconds. A second signal exits immediately.

Power loss or forced termination can leave a stale `LOCK` or partial files.

## The run seems stuck. What should I check?

### A `LOCK` exists with no running process

Read `LOCK` to find the command and temporary directory. Confirm that no process is active. Then delete or rename only that stale `LOCK` and rerun.

### `BLOCKED` exists

Check every `LOCK` path named by `cdor`. A live process may still own one. Remove a `LOCK` only after confirming it is stale. A blocked run does not copy data before it is refused.

### `ERR` exists with partial files

Read `partial_files`, `failed_stage`, and `completed_stages`. Rerun first. Matching files are reused.

Use `--allow-data-overwrite` only to replace target bytes on purpose. Do not use it to hide an unexpected source or destination mismatch.

### `COMPLETE` exists with no new version

The run completed without changes. This is not a failure. A `version` of `null` means no catalog version was used.

### Data was copied but `COMPLETE` is missing

Rerun `promote`. It keeps matching copies and finishes publishing metadata. Do not delete target data unless the source or target is wrong.

## How do I resume a failed run?

Fix the cause and rerun the same command. There is no separate resume command.

`build` and `clear` start from the inputs again. Read the newest `ERR` first. Use `--dryrun` before another destructive `clear`.

`promote` compares source fingerprints, target bytes, metadata, and the latest `COMPLETE`. It skips matching files and retries missing or changed files. It republishes changed Collections and required parents. An unchanged rerun writes `COMPLETE` with `version: null`.

`promote` does not collect garbage. It reports untracked source files. It does not remove unrelated target-only files or old versions.

Before rerunning:

1. Confirm no `cdor` process is using the catalog.
2. Read the newest `ERR`, `BLOCKED`, or `LOCK` record.
3. Fix the source, permissions, credentials, or byte conflict.
4. Remove a stale `LOCK` only after confirming no process owns it. Delete the exact file named by `cdor`.
5. Run the original command again.

Stale locks should be rare. A run that handles an error or signal writes `ERR` and releases its `LOCK`. `promote` retries cleanup for up to eight seconds. `build` and `clear` try once. Forced termination or unavailable storage can still leave a lock.

## How do I delete partial outputs?

Rerun the operation before deleting anything.

- `build`: Run `--dryrun`, fix the input, then run `build` again. Failed staged output is not the published Catalog.
- `clear`: Run `--dryrun --all` or select one Collection. `clear` uses storage tokens and deletes only generated Collection documents, Items, and reports.
- `promote`: Read `ERR` and `partial_files`. Confirm no process is running. Fix the cause and rerun.

For disposable development data, recreate the full local fixture or the exact scratch S3 prefix. The workflow script uses `s3://<s3-bucket>/<s3-prefix>/dev/`, `test/`, and `prod/`. Never bulk-delete from a real environment.

## How do I delete old outputs?

Normal `build` and `promote` runs retain Catalog and Collection versions. The stable root uses `latest-version` to point to the newest Catalog. Documents may also have `predecessor-version` links.

There is no supported `cdor` pruning command. Deleting one old file can break catalog links, Items, assets, or external readers.

If policy requires deletion, test a migration that updates every reference first. Check stable catalog children, `latest-version`, parent and child links, Items, assets, and predecessor links. For disposable tests, recreate the full test root instead of pruning one version.

`cdor clear` deletes generated versions and Items for selected Collections. It then writes empty version `0.1` Collections, updates parents, and advances the stable root. Older Catalog files remain. Their links may point to cleared versions or to the new empty `0.1` Collections.
