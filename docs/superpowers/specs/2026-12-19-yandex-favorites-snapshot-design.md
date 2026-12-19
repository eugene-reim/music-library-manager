# Yandex Favorites Snapshot and Diff Engine Design

## Status

Draft for approval before the implementation plan.

## Intent

Build a deterministic favorites snapshot and diff engine so the product can know which Yandex Music favorite tracks are new, unchanged, renamed or removed from favorites, without ever deleting or modifying local files. The engine uses the existing `sync_run` and `sync_item` target tables and the typed `YandexMusicClient.fetch_favorite_tracks()` method.

Issue #16 acceptance:

- Snapshots store Yandex track identifiers and metadata.
- Diff reports added and removed favorites without deleting local files.
- Interrupted snapshots do not corrupt the previous state.
- Manual full refresh and scheduled refresh are supported.
- Tests cover new, removed, re-added and renamed items.

## Goals

- Persist each successful favorites refresh as a `sync_run` plus per-track `sync_item` rows containing canonical Yandex track identifiers and metadata.
- Compute a safe diff report with added, removed, re-added and renamed/metadata-changed active tracks.
- Preserve the previous successful snapshot if fetching, writing or the worker process is interrupted.
- Provide manual full refresh and scheduled refresh through callable functions and a small CLI.
- Never delete, move or modify local audio files, library rows or files when a favorite disappears.
- Keep the engine reusable by later matching (#17), acquisition (#18) and scheduler/API (#19) tasks.

## Non-goals

- Local-to-Yandex matching confidence and `present`/`uncertain_match`/`source_unavailable` assignment. Until task #17, newly active favorites are stored with status `missing` (not yet matched); statuses copied from prior rows are preserved.
- Downloading missing tracks or creating `source.fetch` jobs (task #18).
- HTTP API endpoints, `/api/v1/yandex/sync` job handlers, persisted job scheduling or retry controls (task #19).
- Web screens (later tasks).
- Playlist monitor changes, playlist acquisition changes, token refresh flows.
- Pagination of favorites beyond the client's full-list contract from #15.
- Deleting old `sync_run`/`sync_item` history or cleaning removed rows.

## Constraints

- Use Python standard library and existing worker/client modules only; no new runtime dependency.
- Use existing `sync_run`/`sync_item` tables; migration `0006` only adds columns/indexes required by this task.
- All diff/run error fields and audit-safe metadata contain no tokens, secrets, raw response bodies or host filesystem paths.
- A favorite removal is only a snapshot status change (`removed_from_favorites`) and never touches local files or catalog ownership.
- Snapshot finalization is atomic in one SQLite write transaction; no partial snapshot is visible as succeeded.
- Tests use local fake client responses and temporary SQLite databases, never real tokens or network.
- No em/en dashes in repository files; English docs/code/commits; Russian chat.

## Resolved builder-check decisions

The following calls were settled in the design before planning:

- Stale age is measured from `heartbeat_at` (falling back to `started_at`). The run heartbeat is refreshed before fetch, after fetch returns and before finalization. Finalization atomically requires the run row to still be `status='running'`; if recovery already marked it failed/interrupted, the final transaction rolls back and raises `FavoritesRunLost` without writing items or changing the baseline.
- Re-added favorites are active rows with status `missing` and `recording_id`/`file_id` set to `NULL`; only the earliest `first_seen_at` is inherited from prior favorites rows for the same `connection_id` with `playlist_uuid IS NULL`. Playlist or legacy monitor rows do not contribute history links to favorites snapshots.

## Approaches considered

### 1. Existing `sync_run`/`sync_item` tables plus new favorites engine (chosen)

Create `worker/yandex_favorites.py` using the target sync tables already defined by Alembic revision `0002_catalog_v2`. Migration `0006_favorites_snapshot` adds `trigger_type`, `diff_json` and active-favorites indexes. Add sync tables and final columns to worker schema (version 7) and column-ensure compatibility.

Chosen because these tables are already the project's documented contract for Yandex synchronization, later matching/download tasks can operate on the same `sync_item` rows, and run history/counters already exist.

### 2. Dedicated favorites snapshot tables

Create separate tables for favorites snapshots and diffs.

Rejected: duplicates the documented `sync_run`/`sync_item` model and creates a future migration/reconciliation burden.

### 3. Extend playlist monitor module directly

Add favorites logic into `worker/yandex_playlist_monitor.py`.

Rejected: mixes two domains in one already large module and complicates testing and later matching reuse.

## Data model and migration

### Existing tables used

`sync_run` already has: `id`, `connection_id`, `playlist_uuid`, `status` (`running`, `succeeded`, `failed`, `cancelled`), `started_at`, `heartbeat_at`, `finished_at`, counts (`added_count`, `removed_count`, `moved_count`, `matched_count`, `missing_count`, `uncertain_count`), `error_code`, `error_summary`, `snapshot_hash`, `legacy_playlist_run_id`, `created_at`.

`sync_item` already has: `id`, `run_id`, `connection_id`, `playlist_uuid`, `track_id`, `recording_id`, `file_id`, `status` (`present`, `missing`, `uncertain_match`, `source_unavailable`, `removed_from_favorites`), title/artists_json/album/duration_ms/album_id/isrc/position/available, `first_seen_at`, `last_seen_at`, `removed_at`, `metadata_hash`, legacy fields, `created_at`, `updated_at`.

Favorites runs use `playlist_uuid = NULL` and `connection_id` (default `default`), with unique existing index `uq_sync_item_run_track` ensuring one item per run/track.

### Migration `0006_favorites_snapshot`

Revises `0005_worker_runtime`:

- `ALTER TABLE sync_run ADD COLUMN trigger_type TEXT NOT NULL DEFAULT 'manual'` storing `manual` or `scheduled` (application-validated).
- `ALTER TABLE sync_run ADD COLUMN diff_json TEXT NOT NULL DEFAULT '{}'` storing the latest run diff report.
- Partial unique index `uq_sync_run_active_favorites` on `sync_run(connection_id)` where `playlist_uuid IS NULL AND status = 'running'` to prevent concurrent favorites refreshes per connection.
- Index `idx_sync_run_favorites` on `sync_run(connection_id, status, started_at)` for latest-run/due queries.

Downgrade drops the new indexes and columns only; existing sync rows are preserved.

Worker `CatalogDB` schema version becomes 7 and includes `sync_run`/`sync_item` final schema plus the new columns/indexes (using `CREATE TABLE IF NOT EXISTS` and `_ensure_columns` for old worker catalogs).

## Snapshot model

### Track identity and metadata

Canonical `Track.track_id` from #15 is used everywhere (`<numeric_id>:<album_id>` or `<numeric_id>`).

Per-track metadata stored in `sync_item`:

- `title`;
- `artists_json` (canonical JSON array of artist names);
- `album`, `duration_ms`, `album_id`, `isrc`;
- `available` (0/1);
- `position` (first-seen order from the favorites response).

`metadata_hash` is SHA-256 of canonical JSON of `title`, `artists`, `album`, `duration_ms`, `album_id`, `isrc`, `available`. `snapshot_hash` is SHA-256 of ordered active items `(track_id, position, metadata_hash)`.

### Previous successful snapshot

The comparison baseline is the latest succeeded favorites run for the same `connection_id` (`playlist_uuid IS NULL`, `status='succeeded'`, ordered by `finished_at DESC, id DESC`). Its active items are `sync_item` rows with status not equal to `removed_from_favorites`.

An active snapshot item is written into the new run for every current favorite. Removed favorites are written into the new run as `removed_from_favorites` rows with prior metadata and `removed_at` set. Previous runs and their items are never modified or deleted.

Status semantics for #16:

- brand-new or re-added active favorite: status `missing` (not yet matched) until #17 updates it, with `recording_id` and `file_id` set to `NULL`;
- unchanged or renamed active favorite copied from the previous active row: preserve previous status, `recording_id`, `file_id` and `first_seen_at`;
- disappeared previous active favorite: new row status `removed_from_favorites`, preserving metadata, position, available, first/last seen and prior recording/file links; `removed_at = now`;
- `first_seen_at` for re-added tracks preserves the earliest previous first-seen timestamp from favorites rows for the same `connection_id` with `playlist_uuid IS NULL`, otherwise now; playlist/legacy rows are excluded from favorites history.

## Diff report

`refresh_favorites` returns and stores in `sync_run.diff_json` a JSON-safe report:

```
{
  "run_id": "sync_<hex>",
  "connection_id": "default",
  "trigger_type": "manual",
  "status": "succeeded",
  "snapshot_hash": "...",
  "counts": {
    "added": 2,
    "removed": 1,
    "re_added": 1,
    "renamed": 1,
    "active": 5,
    "matched": 0,
    "missing": 5,
    "uncertain": 0
  },
  "added": [track summaries],
  "removed": [track summaries],
  "re_added": [track IDs inside added subset],
  "renamed": [{"track_id": "...", "before": summary, "after": summary}]
}
```

Track summaries contain safe metadata: `track_id`, `title`, `artists`, `album`, `album_id`, `duration_ms`, `available`, `isrc`.

Diff rules:

- `added`: current IDs not in previous active IDs, including re-added IDs;
- `removed`: previous active IDs absent from current favorites;
- `re_added`: added IDs with a historical `removed_from_favorites` row for the same connection/track before this run;
- `renamed`: IDs active in both previous and current whose `metadata_hash` differs (title, artists, album, duration, IDs, availability or ISRC change); report before/after summaries;
- unchanged active IDs produce no added/removed/renamed entry.

`sync_run` counters are updated to match: `added_count = len(added)`, `removed_count = len(removed)`, `matched_count = active status present count`, `missing_count = active status missing count`, `uncertain_count = active status uncertain_match count`, `moved_count = 0`.

## Refresh lifecycle and interruption safety

Public functions in `worker/yandex_favorites.py`:

- `refresh_favorites(db, client, *, connection_id='default', trigger_type='manual', now=None, stale_seconds=None) -> dict`;
- `latest_favorites_run(db, connection_id='default', *, status=None) -> dict | None`;
- `recover_stale_favorites_runs(db, *, now=None, stale_seconds=None, connection_id=None) -> list[dict]`;
- `favorites_due(db, *, connection_id='default', interval_seconds, now_epoch=None) -> bool`;
- `run_favorites_loop(db, client, *, connection_id='default', interval_seconds=None, sleep=time.sleep, clock=time.time, should_stop=None) -> int`.

Configuration:

- `YANDEX_FAVORITES_SYNC_INTERVAL_SECONDS` default 3600;
- `YANDEX_FAVORITES_RUN_STALE_SECONDS` default 1800;
- `YANDEX_FAVORITES_CONNECTION_ID` default `default`.

Lifecycle:

1. Validate `connection_id` non-empty safe token and `trigger_type` in `manual`/`scheduled`.
2. Recover stale running favorites runs older than stale threshold, measured from `heartbeat_at` falling back to `started_at`, as failed with safe error code `interrupted` and summary; previous succeeded snapshot stays untouched.
3. Start a new `sync_run` with id `sync_<uuid4.hex>`, status `running`, trigger type, started/created/heartbeat timestamps. If another running favorites run exists for the connection, raise `FavoritesSyncInProgress` (safe message) without touching it; partial unique index also blocks races.
4. Refresh the run heartbeat (`heartbeat_at` update) before and after `client.fetch_favorite_tracks()` outside the database write transaction. On any fetch error mark the new run `failed` with a safe mapped error code (`auth_error`, `rate_limited`, `upstream_unavailable`, `protocol_error`, `fetch_failed`) and safe summary without tokens/raw response; re-raise the safe exception. Previous succeeded run is unchanged.
5. Finalize the snapshot in one `BEGIN IMMEDIATE` transaction:
   - conditionally verify/update the run row only while `id` matches and `status='running'`; if it is no longer running because stale recovery or another state change happened, roll back and raise `FavoritesRunLost`;
   - load the previous succeeded run and active/removed history;
   - compute diff from the fetched normalized tracks;
   - write new-run `sync_item` rows (active and newly removed);
   - update the run counts, snapshot hash, diff JSON, status `succeeded`, finished/heartbeat timestamps and clear errors;
   - commit.
6. Any exception during finalization rolls back the whole transaction; mark the run failed with safe code `snapshot_write_failed` only when it is still `running` (without modifying previous runs), then re-raise. A crash before or during the transaction leaves the run `running` with no partial succeeded snapshot; recovery marks it failed later while the previous succeeded run remains baseline. If recovery already won, the late worker gets `FavoritesRunLost` and writes no snapshot items or success state.

Manual full refresh always calls `refresh_favorites` with `trigger_type='manual` regardless of interval. Scheduled refresh uses `run_favorites_loop` with `trigger_type='scheduled'`: it refreshes when `favorites_due` is true based on the latest terminal favorites run `finished_at` (or immediately when none exists), records failures safely and continues after sleeping until the next interval or stop signal.

## CLI

Create `worker/yandex_favorites.py` CLI:

- `refresh`: run one manual full refresh, print safe JSON diff report, exit 0 on success and 1 on failure with safe stderr message;
- `run`: run scheduled loop until interrupted/stopped, catching `KeyboardInterrupt`; safe logs/errors only.

Arguments:

- `--token-file` optional; resolved through `load_token` (explicit file, `YANDEX_MUSIC_TOKEN_FILE`, `YANDEX_MUSIC_ACCESS_TOKEN`);
- `--connection-id` default from `YANDEX_FAVORITES_CONNECTION_ID` or `default`;
- `--database-dir` default `MUSIC_DATABASE_DIR` or `/music/database`; `--database-file` optional override;
- `--interval` optional override for `run` (positive seconds);
- `refresh` ignores `--interval` and always performs full refresh.

The CLI catches Yandex client/auth/protocol errors and prints only safe messages/codes; tokens never appear in logs or output.

## Tests and verification

Create `worker/test_yandex_favorites.py` with temporary SQLite and fake clients:

- initial snapshot stores canonical IDs/metadata/hash and reports all tracks added;
- unchanged refresh produces empty added/removed/renamed diff and keeps previous run/items intact;
- new track and removed favorite: added/removed report, removed row status removed_from_favorites, local file bytes untouched, previous run intact;
- re-added favorite: added and re_added report, active status missing, removed_at cleared, original first_seen_at preserved;
- renamed favorite: renamed report with before/after metadata, no added/removed, metadata updated, prior matched status preserved;
- interrupted fetch/finalization: failed run safe error, previous succeeded snapshot unchanged, later refresh succeeds; stale running recovery measured from heartbeat marks interrupted; concurrent active run raises in-progress and unique index blocks; a recovered run whose original worker later tries to finalize raises `FavoritesRunLost` and writes nothing;
- manual vs scheduled trigger stored; `favorites_due` uses interval; loop performs scheduled refresh at clock boundary using fake sleep/clock/should_stop and survives a fetch failure;
- CLI refresh/run argument handling and safe output with fake token/client; no local file operations;
- migration `0006_favorites_snapshot`: fresh head, upgrade from `0005_worker_runtime` preserving sync rows, downgrade drops only new columns/indexes; worker `CatalogDB` schema version 7 creates/updates sync tables and columns.

Full verification: `.venv/bin/python -m ruff check .`, `.venv/bin/python -m pytest -q`, `.venv/bin/python -m unittest discover -s worker -p 'test_*.py' -q`, `git diff --check`.

## Documentation

Add `docs/yandex-favorites.md` documenting snapshot/diff rules, schema/migration 0006, interruption safety, manual/scheduled CLI and no-delete guarantees. Update `docs/yandex-music-client.md`, `docs/yandex-playlist-monitor.md`, `docs/architecture.md`, `docs/current-state.md`, `docs/deployment.md`, `README.md` and `worker/README.md` references.

## Decisions left to the implementation plan

- Exact private helper names for metadata hashing, diff computation and item copying.
- Exact CLI option names beyond the required behavior (keep consistent with playlist monitor).
- Exact safe summary wording per error mapping.
- Whether stale recovery runs on module import or only refresh/loop entry points (must be deterministic and testable).
