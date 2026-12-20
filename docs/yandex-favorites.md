# Yandex Music Favorites Snapshot and Diff Engine

`worker/yandex_favorites.py` persists Yandex Music favorites as deterministic snapshots in the existing `sync_run` and `sync_item` tables, computes added, removed, re-added and renamed differences, and exposes manual and scheduled refresh commands. It uses the shared client in `worker/yandex_music_client.py`; see [yandex-music-client.md](yandex-music-client.md) for token sources, masking, typed favorites calls and retry rules.

The engine never deletes, moves or modifies local audio files, catalog rows or files in `library`. Removing a track from Yandex Music favorites is recorded only as a snapshot status change. Matching snapshots to local recordings, confidence/evidence, synchronization review and manual invalidation are documented in [yandex-favorites-matching.md](yandex-favorites-matching.md).

## Scope

Implemented in issue #16:

- atomic persistence of Yandex Music favorites snapshots;
- diff reports for added, removed, re-added and renamed active tracks;
- interruption fencing, stale run recovery and one active refresh per connection;
- manual full refresh and a scheduled refresh loop with a standalone CLI;
- Alembic migration `0006_favorites_snapshot` and worker schema version 7.

Not implemented yet:

- automatic invocation of matching from the scheduled/API runtime (#19); matching itself is implemented as the standalone `worker/yandex_matching.py` engine and CLI documented in [yandex-favorites-matching.md](yandex-favorites-matching.md);
- missing-track acquisition or download jobs (#18);
- HTTP API endpoints, `/api/v1/yandex/sync` jobs and persisted scheduling in the worker/API runtime (#19);
- web screens for Yandex favorites (#25).

Refresh alone stores new and re-added active favorites with status `missing`; unchanged and renamed active favorites keep the status and links copied from the previous active row. Running `match_favorites` or `worker/yandex_matching.py match` evaluates confidence/evidence, updates matched links and sends uncertain cases to review.

## Snapshot model

Each refresh uses `sync_run` rows with `playlist_uuid = NULL`, `connection_id` set to the configured connection (default `default`) and a run id in the form `sync_<uuid4.hex>`. Playlist monitor rows are separate and do not contribute favorites history.

Per-track data is stored in `sync_item`:

- canonical `track_id` from `YandexMusicClient.fetch_favorite_tracks()`;
- metadata: `title`, `artists_json`, `album`, `duration_ms`, `album_id`, `isrc`, `available` and response order in `position`;
- `metadata_hash`, the SHA-256 digest of canonical JSON metadata;
- `snapshot_hash` on the run, the SHA-256 digest of ordered active `(track_id, position, metadata_hash)` entries.

The comparison baseline is the latest succeeded favorites run for the same `connection_id` ordered by `finished_at DESC, id DESC`. Its active rows are `sync_item` rows with status other than `removed_from_favorites`. Previous runs and items are never modified or deleted.

Status rules:

- new or re-added active favorites: status `missing`, `recording_id` and `file_id` are `NULL`;
- unchanged or renamed active favorites: copy status, `recording_id`, `file_id` and `first_seen_at` from the previous active row;
- removed favorites: create a new row with status `removed_from_favorites`, preserving prior metadata, position, availability, first/last seen timestamps and recording/file links, and set `removed_at` to the refresh time;
- `first_seen_at` for a re-added track uses the earliest prior favorites `first_seen_at` for the same `connection_id` with `playlist_uuid IS NULL`, otherwise the current refresh time. Playlist and legacy rows are excluded from this history.

## Diff report

The returned report is also stored in `sync_run.diff_json`:

```json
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
  "added": [],
  "removed": [],
  "re_added": ["track-id"],
  "renamed": []
}
```

Track summaries contain safe metadata: `track_id`, `title`, `artists`, `album`, `album_id`, `duration_ms`, `available` and `isrc`.

Diff rules:

- `added` contains current favorites absent from the previous active set, including re-added favorites;
- `removed` contains previous active favorites absent from the current fetch;
- `re_added` is the subset of added track IDs with a historical `removed_from_favorites` row for the same connection and track;
- `renamed` contains tracks active in both snapshots whose `metadata_hash` changed, with `before` and `after` summaries;
- unchanged tracks produce no added, removed or renamed entry.

Run counters mirror the report: `added_count`, `removed_count`, `matched_count` for active `present` rows, `missing_count` for active `missing` rows, `uncertain_count` for active `uncertain_match` rows and `moved_count = 0`.

## Interruption safety and concurrency

Finalization runs in one `BEGIN IMMEDIATE` transaction and writes the whole new snapshot, diff and counters atomically. A partial snapshot is never visible as succeeded.

- Refresh validates `connection_id` and `trigger_type` (`manual` or `scheduled`).
- Stale running favorites runs older than the stale threshold are marked failed with `error_code = interrupted` using `COALESCE(heartbeat_at, started_at)` as the last activity time.
- One running favorites run per connection is enforced by the application and by the partial unique index `uq_sync_run_active_favorites`.
- The worker refreshes `heartbeat_at` before and after fetching favorites outside the write transaction.
- Finalization conditionally requires the run row to still have `status = 'running'`. If stale recovery already marked it failed, the transaction rolls back and the worker raises `FavoritesRunLost` without writing items or marking success.
- Fetch errors map to safe codes and summaries; the run is marked failed and the previous successful snapshot remains the baseline.
- A failure during finalization rolls back all snapshot changes, marks the still-running run failed with `snapshot_write_failed`, and preserves the previous run.

Safe error codes stored in `sync_run.error_code`:

| Code | Meaning |
| --- | --- |
| `auth_error` | `YandexAuthError` during favorites fetch |
| `rate_limited` | `YandexRateLimitError` |
| `upstream_unavailable` | `YandexUnavailableError` |
| `protocol_error` | `YandexProtocolError` |
| `fetch_failed` | other fetch failure |
| `snapshot_write_failed` | error while writing or finalizing the snapshot |
| `interrupted` | stale running favorites run recovered as failed |

Stored error summaries and CLI errors contain no tokens, client secrets, raw response bodies or host paths. Fetch exceptions are re-raised with safe messages while preserving their exception class and retry metadata where available.

## Schema and migration

Migration `0006_favorites_snapshot` revises `0005_worker_runtime` and adds to `sync_run`:

- `trigger_type TEXT NOT NULL DEFAULT 'manual'`;
- `diff_json TEXT NOT NULL DEFAULT '{}'`;
- partial unique index `uq_sync_run_active_favorites` on `sync_run(connection_id)` where `playlist_uuid IS NULL AND status = 'running'`;
- index `idx_sync_run_favorites` on `sync_run(connection_id, status, started_at)`.

Downgrade drops only these indexes and columns and keeps existing sync rows. The worker `CatalogDB` schema was raised to version 7 by this snapshot migration; migration `0007_yandex_matching` described in [yandex-favorites-matching.md](yandex-favorites-matching.md) raises it to version 8. Back up the catalog database before applying migrations to an existing database.

## Configuration

Environment variables:

- `YANDEX_FAVORITES_SYNC_INTERVAL_SECONDS`: scheduled refresh interval in seconds, default `3600`;
- `YANDEX_FAVORITES_RUN_STALE_SECONDS`: stale running run threshold in seconds, default `1800`;
- `YANDEX_FAVORITES_CONNECTION_ID`: default favorites connection ID, default `default`;
- token sources: `--token-file`, `YANDEX_MUSIC_TOKEN_FILE` or `YANDEX_MUSIC_ACCESS_TOKEN`, resolved through `load_token`;
- database path: `--database-file` explicit override, otherwise `MUSIC_DATABASE_FILE` or `MUSIC_DATABASE_DIR/catalog.sqlite3` with default `/music/database`.

## Commands

Run from the repository root or from the worker directory. Keep tokens in environment variables or a secret file mounted only into the worker. Never paste tokens into chat, issues or logs.

Manual full refresh, which ignores `--interval` and prints the safe JSON diff report:

```sh
python3 worker/yandex_favorites.py refresh \
  --token-file /run/secrets/yandex-music-token.json \
  --connection-id default
```

Scheduled loop with the configured interval, until interrupted:

```sh
python3 worker/yandex_favorites.py run \
  --token-file /run/secrets/yandex-music-token.json \
  --interval 3600
```

Shared options: `--token-file`, `--connection-id`, `--database-dir`, `--database-file` and `--interval` for `run`. `refresh` returns 0 after printing a successful report and 1 on a safe Yandex or favorites failure. `run` catches `KeyboardInterrupt` and returns 0. Configuration errors such as an invalid interval or connection ID return 2 with a safe message.

The scheduled loop refreshes immediately when there is no terminal favorites run, then waits for the remaining interval based on the latest terminal favorites run timestamp. Fetch failures are recorded as failed scheduled runs, logged safely and retried after the next interval; one failure does not stop the loop. The loop is a standalone CLI in this stage and is not yet wired into the Compose worker service or a persisted job scheduler.

## Verification

Run focused and full checks:

```sh
.venv/bin/python -m unittest discover -s worker -p 'test_yandex_favorites.py' -q
.venv/bin/python -m unittest discover -s worker -p 'test_*.py' -q
.venv/bin/python -m ruff check .
.venv/bin/python -m pytest -q
git diff --check
```

`worker/test_yandex_favorites.py` uses temporary `CatalogDB` databases and fake clients only; no real tokens or network calls are used.
