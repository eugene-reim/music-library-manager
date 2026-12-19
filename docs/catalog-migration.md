# Catalog schema v2 migration

Alembic revisions `0002_catalog_v2` and `0003_duplicate_checks` extend the existing worker catalog schema with the target domain entities and persisted duplicate check results while preserving existing worker tables, columns and data. `0003_duplicate_checks` adds only the `duplicate_checks` table and its indexes; see `docs/duplicate-service.md` for its fields and use.

## What the migration adds

- `files.revision`, `review_queue.revision` and `quality_upgrades.revision` with default `1` for optimistic concurrency.
- `quality_upgrades.candidate_file_id` linked to a staged replacement file, with a partial unique index allowing one upgrade per candidate.
- `sources` rebuilt to allow linking a source to a file, a quality upgrade or a sync item, with optional provider, format, quality label, availability and evidence fields. Existing file-linked sources are preserved.
- `sync_run` and `sync_item` tables for synchronization history, counters and per-track match statuses.
- Legacy Yandex monitor tables (`yandex_playlists`, `yandex_playlist_items`, `yandex_playlist_runs`, `yandex_playlist_changes`, `yandex_playlist_acquisitions`) remain untouched. Existing runs and current playlist items are copied into `sync_run` and `sync_item`; change and acquisition history stays in the legacy tables.
- Partial unique indexes `uq_files_one_active_per_recording` and `uq_files_one_pending_replacement_per_recording` enforcing one active file and one staged replacement candidate per recording.
- Existing worker inserts continue to work because new columns are nullable or have defaults, and old table and column names remain available.

Operational job, idempotency and audit tables are not part of this revision and will be added with later tasks.

## Before migration

1. Stop every writer: the old `music-catalog` worker, the new worker and any bulk import or playlist monitor process.
2. Back up the catalog database:

   ```sh
   sqlite3 /home/eugene/Music/database/catalog.sqlite3 \
     ".backup '/home/eugene/Music/database/catalog.sqlite3.bak-$(date +%Y%m%d-%H%M%S)'"
   ```

3. Verify the backup opens and contains expected row counts:

   ```sh
   sqlite3 /home/eugene/Music/database/catalog.sqlite3.bak-<timestamp> \
     "SELECT (SELECT COUNT(*) FROM artists), (SELECT COUNT(*) FROM files);"
   ```

4. Run the migration on a copy first. The migration checks for duplicate active files and duplicate `pending_replacement` files before changing anything. If duplicates exist, it stops with a clear error; resolve them manually before retrying. It never deletes or merges files automatically.

## Applying the migration

Host run with an explicit database path:

```sh
MLM_DATABASE_PATH=/path/to/catalog.sqlite3 alembic upgrade head
```

Container run after following `docs/deployment.md`:

```sh
docker compose -f /opt/docker/media/compose.yml \
  --profile mlm run --rm music-library-web alembic upgrade head
```

The live database is not migrated by the repository change itself. Apply it only with explicit approval after a verified backup.

## Verification after migration

```sh
sqlite3 /path/to/catalog.sqlite3 "
  SELECT version_num FROM alembic_version;
  SELECT name FROM sqlite_master
   WHERE type = 'index'
     AND name IN ('uq_files_one_active_per_recording',
                  'uq_files_one_pending_replacement_per_recording');
  SELECT COUNT(*) FROM artists;
  SELECT COUNT(*) FROM files;
  SELECT COUNT(*) FROM review_queue;
  SELECT COUNT(*) FROM sync_run;
  SELECT COUNT(*) FROM sync_item;
"
```

Expected:

- `alembic_version.version_num` is `0003_duplicate_checks`.
- Both unique indexes are present.
- Old counts for artists, files, reviews, quality upgrades, history and manual overrides match the pre-migration backup.
- `sync_run` and `sync_item` contain the mapped legacy runs and items; old `yandex_*` tables and row counts are unchanged.
- The old worker can still read the database through its existing table and column names.

## Rollback

The primary rollback path is restoring the pre-migration backup:

1. Stop every writer and the web/API service.
2. Move the migrated database and its `-wal`/`-shm` files aside, then copy the backup to the catalog path.
3. Start the old worker and verify row counts and a sample of records.

Do not delete audio volumes or quarantine files during rollback.

Alembic downgrade is also available on a copy:

```sh
MLM_DATABASE_PATH=/path/to/copy.sqlite3 alembic downgrade 0001_initial
```

Downgrade behavior:

- Revision `0003_duplicate_checks` drops the `duplicate_checks` table when downgrading to `0002_catalog_v2` or lower.
- On a fresh or backend-only catalog without `schema_meta`, revision `0002_catalog_v2` tables are dropped, returning to the `0001_initial` artists baseline.
- On an existing worker catalog with `schema_meta`, added tables, indexes and columns are removed and `sources` returns to its old file-only shape while old data stays intact.
- Downgrade refuses before changing the schema if any `sources` row has no `file_id`, because that data cannot fit the old schema. Use the backup restore path in that case.
