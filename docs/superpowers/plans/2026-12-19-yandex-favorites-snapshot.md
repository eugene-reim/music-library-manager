# Yandex Favorites Snapshot and Diff Engine Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Persist atomic Yandex Music favorites snapshots in `sync_run`/`sync_item`, compute added/removed/re-added/renamed diffs without touching local files, and expose manual and scheduled refresh.

**Architecture:** New `worker/yandex_favorites.py` normalizes `YandexMusicClient.fetch_favorite_tracks()` results, creates a running `sync_run`, fetches outside the write transaction, and finalizes a full snapshot plus diff in one `BEGIN IMMEDIATE` transaction fenced on the run still being running. Migration `0006_favorites_snapshot` and worker schema v7 add trigger/diff columns and active-favorites indexes to existing sync tables. CLI commands `refresh` (manual) and `run` (scheduled loop) reuse `load_token`/`YandexMusicClient`.

**Tech Stack:** Python 3.12 standard library, SQLite WAL, Alembic, unittest/pytest, ruff.

**Spec:** `docs/superpowers/specs/2026-12-19-yandex-favorites-snapshot-design.md`

## Global Constraints

- Favorites runs use `playlist_uuid = NULL`, `connection_id` default `default`, run id `sync_<uuid4.hex>`.
- Canonical `Track.track_id` from the client is stored unchanged; metadata includes title, artists_json, album, duration_ms, album_id, isrc, position, available and metadata_hash.
- Previous successful snapshot baseline is latest succeeded favorites run for the connection ordered by `finished_at DESC, id DESC`; previous runs/items are never modified or deleted.
- Active new/re-added favorites have status `missing`, recording_id/file_id NULL, first_seen_at from earliest prior favorites row (`playlist_uuid IS NULL`, same connection) if any else now; unchanged/renamed rows preserve status, recording_id, file_id, first_seen_at; removed rows use status `removed_from_favorites` with prior metadata and links; local files are never touched.
- Diff report has `added` (all new IDs including re-added), `removed`, `re_added` subset IDs, `renamed` before/after summaries; store in `sync_run.diff_json` and return.
- Stale age uses `heartbeat_at` falling back to `started_at`; heartbeat refreshed before/after fetch; finalization conditionally requires `status='running'` and raises `FavoritesRunLost` if recovery won; stale threshold `YANDEX_FAVORITES_RUN_STALE_SECONDS` default 1800.
- Interval `YANDEX_FAVORITES_SYNC_INTERVAL_SECONDS` default 3600; connection env `YANDEX_FAVORITES_CONNECTION_ID` default `default`; triggers only `manual` or `scheduled`.
- Safe errors/output contain no tokens, secrets, raw response bodies or host paths. No em/en dashes; English docs/code/commits; Russian chat.

## Review Focus

1. Interrupted fetch/finalization or stale recovery racing a late worker: tasks 2-3 test failed run safe error, previous snapshot untouched, stale heartbeat interruption and `FavoritesRunLost` with no items/success.
2. Re-added/renamed/removed identity semantics and link preservation: task 2 tests re-added status missing/NULL links with inherited first_seen_at, renamed before/after with prior status preserved, removed rows with links but local file bytes untouched.
3. Concurrent refreshes for one connection: task 3 tests active run rejection `FavoritesSyncInProgress` and partial unique index enforcement.
4. Diff mismatch/hash drift: task 2 tests unchanged empty diff, snapshot_hash changes on metadata/position changes, counts active/matched/missing/uncertain and diff stored in run and item rows.
5. Scheduled refresh timing/failure recovery and CLI safety: task 4 tests due interval from latest terminal run, loop survives fetch failure, manual trigger ignores interval, CLI outputs safe JSON/error without token.

---

### Task 1: Migration 0006 and worker sync schema

**Files:**
- Create: `backend/migrations/versions/0006_favorites_snapshot.py`
- Modify: `worker/catalog_core.py` (`SCHEMA_VERSION`, `SCHEMA`, `_ensure_columns`)
- Create: `tests/backend/test_migration_v6.py`
- Modify: `tests/backend/test_migrations.py`, `tests/backend/test_migration_v2.py`, `tests/backend/test_migration_v3.py`, `tests/backend/test_migration_v4.py`, `tests/backend/test_migration_v5.py`, `worker/test_quality_schema.py`, `worker/test_yandex_playlist.py` and any worker test asserting current schema version/head

**Interfaces:**
- Produces migration revision `0006_favorites_snapshot` revising `0005_worker_runtime`.
- Adds `sync_run.trigger_type TEXT NOT NULL DEFAULT 'manual'` and `sync_run.diff_json TEXT NOT NULL DEFAULT '{}'`.
- Adds `uq_sync_run_active_favorites` on `sync_run(connection_id)` where `playlist_uuid IS NULL AND status='running'` and `idx_sync_run_favorites` on `sync_run(connection_id, status, started_at)`.
- Worker `SCHEMA_VERSION = 7`; worker SCHEMA includes `sync_run`/`sync_item` final schema with new columns/indexes and `_ensure_columns` adds missing new `sync_run` columns on opening older worker catalogs.

- [ ] **Step 1: Write failing migration/schema tests**

`tests/backend/test_migration_v6.py`:
- fresh head has columns `trigger_type`, `diff_json`, both indexes and version `0006_favorites_snapshot`;
- upgrade from `0005_worker_runtime` preserving existing `sync_run`/`sync_item` rows (defaults manual/`{}`) and allowing one running favorites row per connection while blocking a second same connection;
- downgrade to `0005_worker_runtime` drops only the new indexes/columns and preserves rows;
- opening an old worker schema v6 database through `CatalogDB` creates/updates sync tables, adds columns/indexes and reports schema version 7.

Update existing head assertions to `0006_favorites_snapshot` and worker current schema assertions to 7, preserving migration-specific intermediate assertions.

- [ ] **Step 2: Run tests and verify RED**

Run: `.venv/bin/python -m pytest tests/backend/test_migration_v6.py -q`
Expected: FAIL missing revision/columns/indexes.

- [ ] **Step 3: Implement migration and worker schema**

Create revision with ALTER TABLE ADD COLUMN, indexes and downgrade dropping indexes then columns. Add final `sync_run`/`sync_item` DDL (matching migration 0002 plus new columns) and indexes to `worker/catalog_core.py`; add `_ensure_columns` additions for `sync_run`; bump `SCHEMA_VERSION = 7`.

- [ ] **Step 4: Run migration/schema tests GREEN**

Run: `.venv/bin/python -m pytest tests/backend/test_migration_v6.py tests/backend/test_migrations.py tests/backend/test_migration_v2.py tests/backend/test_migration_v3.py tests/backend/test_migration_v4.py tests/backend/test_migration_v5.py -q` and `.venv/bin/python -m unittest discover -s worker -p 'test_quality_schema.py' -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/migrations/versions/0006_favorites_snapshot.py worker/catalog_core.py tests/backend/test_migration_v6.py tests/backend/test_migrations.py tests/backend/test_migration_v2.py tests/backend/test_migration_v3.py tests/backend/test_migration_v4.py tests/backend/test_migration_v5.py worker/test_quality_schema.py worker/test_yandex_playlist.py
git commit -m "feat: add favorites snapshot schema migration"
```

---

### Task 2: Favorites snapshot and diff engine core

**Files:**
- Create: `worker/yandex_favorites.py`
- Create: `worker/test_yandex_favorites.py`

**Interfaces:**
- Produces `FavoritesSyncError(Exception)`, `FavoritesSyncInProgress(FavoritesSyncError)`, `FavoritesRunLost(FavoritesSyncError)`.
- Produces `normalize_favorites(tracks: Sequence[Track]) -> List[Dict[str, Any]]` (items with track metadata, position, metadata_hash, canonical snapshot key) and `snapshot_hash(items: Sequence[Mapping[str, Any]]) -> str`.
- Produces `latest_favorites_run(db, connection_id: str = 'default', *, status: Optional[str] = None) -> Optional[Dict[str, Any]]`.
- Produces `refresh_favorites(db, client, *, connection_id: str = 'default', trigger_type: str = 'manual', now: Optional[str] = None, stale_seconds: Optional[int] = None) -> Dict[str, Any]`.
- Produces `favorites_due(db, *, connection_id: str = 'default', interval_seconds: int, now_epoch: Optional[float] = None) -> bool` and `recover_stale_favorites_runs(db, *, now: Optional[str] = None, stale_seconds: Optional[int] = None, connection_id: Optional[str] = None) -> List[Dict[str, Any]]` (stubs/implementations as needed for task 2 lifecycle).
- Refresh supports future-compatible status preservation: active new/re-added `missing` with NULL links, unchanged/renamed preserve prior status/links/first_seen_at, removed row status `removed_from_favorites` with prior metadata/links, diff stored/returned.

- [ ] **Step 1: Write failing engine tests**

In `worker/test_yandex_favorites.py` using temp `CatalogDB` and fake client returning `Track` lists:
- initial refresh creates succeeded run with trigger manual, canonical track IDs/metadata/artists_json/metadata_hash/snapshot_hash, added list all, counts active/missing, all active rows status missing links NULL;
- unchanged second refresh has empty added/removed/re_added/renamed, creates new run, prior run/items intact;
- added + removed refresh: added/removed report and removed row status removed_from_favorites with prior metadata/links, local file bytes under a temp library untouched, previous run intact;
- re-added after removal: appears in added and re_added, active status missing, NULL links, `removed_at` NULL, earliest prior favorites `first_seen_at` preserved, playlist/legacy row does not affect favorites history;
- renamed active same track_id with changed title/artists: renamed report before/after, no added/removed, metadata updated/hash changed, prior status/links/first_seen_at preserved (seed prior status present/uncertain);
- counts matched/missing/uncertain reflect preserved statuses, diff_json equals returned report, snapshot_hash changes on metadata/position changes;
- trigger validation rejects invalid trigger_type/connection_id with ValueError; `latest_favorites_run` selects latest succeeded and `favorites_due` returns true when no run or interval elapsed and false before interval using latest terminal finished_at.

- [ ] **Step 2: Run tests and verify RED**

Run: `.venv/bin/python -m unittest discover -s worker -p 'test_yandex_favorites.py' -q`
Expected: FAIL importing module/functions.

- [ ] **Step 3: Implement normalization, hashing, diff and normal snapshot finalization**

Use stdlib sqlite transactions (`BEGIN IMMEDIATE`) and `catalog_core.now_iso`; run id `sync_<uuid4.hex>`; normalize metadata/hash/snapshot hash; implement latest/due queries, previous active/removed history queries filtered by connection and `playlist_uuid IS NULL`; write full snapshot rows and removed rows; update run counts/status/hash/diff. Implement fetch failure mapping and finalization failure rollback per lifecycle so previous state stays untouched.

- [ ] **Step 4: Run focused tests GREEN and full worker tests once**

Run: `.venv/bin/python -m unittest discover -s worker -p 'test_yandex_favorites.py' -q` and `.venv/bin/python -m unittest discover -s worker -p 'test_*.py' -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add worker/yandex_favorites.py worker/test_yandex_favorites.py
git commit -m "feat: add favorites snapshot and diff engine"
```

---

### Task 3: Interruption fencing, stale recovery and concurrency

**Files:**
- Modify: `worker/yandex_favorites.py`
- Modify: `worker/test_yandex_favorites.py`

**Interfaces:**
- Produces `refresh_run_heartbeat(db, run_id: str, *, now: Optional[str] = None) -> bool` updating `heartbeat_at` only while run is running.
- `recover_stale_favorites_runs` marks running favorites runs stale by `COALESCE(heartbeat_at, started_at)` older than `stale_seconds` as failed error_code `interrupted` with safe summary and finished_at/updated_at.
- `refresh_favorites` calls stale recovery, enforces one active run per connection (`FavoritesSyncInProgress` on existing running/unique race), refreshes heartbeat before/after fetch, and finalizes only when the run row is still running; otherwise raises `FavoritesRunLost` with no item writes or success update.
- Fetch error mapping: `YandexAuthError` -> `auth_error`, `YandexRateLimitError` -> `rate_limited`, `YandexUnavailableError` -> `upstream_unavailable`, `YandexProtocolError` -> `protocol_error`, other -> `fetch_failed`; safe summaries without tokens/raw bodies; original safe exception re-raised after run failed.
- Finalization exception marks run failed `snapshot_write_failed` only while running, rolls back all changes and re-raises.

- [ ] **Step 1: Write failing lifecycle tests**

Add tests:
- fetch failure for each mapped client exception marks run failed with expected safe error code/summary, no items, previous succeeded unchanged, exception re-raised and no token in stored text;
- client fetch callback inspects run `heartbeat_at` refreshed before fetch and after return; heartbeat helper returns False for non-running/missing run;
- stale recovery uses heartbeat_at first, falls back to started_at, marks only stale running favorites runs interrupted and leaves recent/playlist rows untouched;
- concurrent refresh: existing running favorites run raises `FavoritesSyncInProgress`, no second run; direct duplicate insert violates `uq_sync_run_active_favorites`;
- stale recovery racing a late worker: fake client's fetch calls `recover_stale_favorites_runs` with future time marking its own run interrupted; refresh then raises `FavoritesRunLost`, writes no items, run stays interrupted/failed and previous succeeded snapshot intact;
- write-phase failure (e.g. injected SQLite trigger/exception during item insert) rolls back items/run success, marks run failed snapshot_write_failed when still running, previous intact, later refresh succeeds.

- [ ] **Step 2: Run tests and verify RED**

Run: `.venv/bin/python -m unittest discover -s worker -p 'test_yandex_favorites.py' -q`
Expected: FAIL on missing fencing/recovery behavior and named exceptions.

- [ ] **Step 3: Implement heartbeat updates, stale recovery, conditional finalization and error mapping**

Use `BEGIN IMMEDIATE` conditional `UPDATE ... WHERE id=? AND status='running'` rowcount for finalization fence; update heartbeat outside transaction before/after fetch; recover stale under write lock; map exceptions safely with class/status-derived safe messages (no raw exception body). Ensure finalization exception path rolls back before marking failed.

- [ ] **Step 4: Run tests GREEN**

Run: `.venv/bin/python -m unittest discover -s worker -p 'test_yandex_favorites.py' -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add worker/yandex_favorites.py worker/test_yandex_favorites.py
git commit -m "feat: fence favorites snapshots against interruption and races"
```

---

### Task 4: Scheduled refresh loop and CLI

**Files:**
- Modify: `worker/yandex_favorites.py`
- Modify: `worker/test_yandex_favorites.py`

**Interfaces:**
- Produces `run_favorites_loop(db, client, *, connection_id: str = 'default', interval_seconds: Optional[int] = None, sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.time, should_stop: Optional[Callable[[], bool]] = None) -> int`.
- Interval from arg or `YANDEX_FAVORITES_SYNC_INTERVAL_SECONDS` default 3600; scheduled refresh calls `refresh_favorites(..., trigger_type='scheduled')` when `favorites_due` true (or immediately when no terminal run), catches failures safely and continues waiting until next interval/stop.
- Produces CLI `main(argv=None) -> int` for `worker/yandex_favorites.py` commands `refresh` and `run` with args `--token-file`, `--connection-id`, `--database-dir`, `--database-file`, `--interval`; token resolved through `load_token`; `refresh` prints safe JSON diff report and returns 0/1; `run` runs loop until KeyboardInterrupt and returns 0.

- [ ] **Step 1: Write failing loop and CLI tests**

Add tests:
- `run_favorites_loop` with fake clock/sleep/should_stop executes scheduled refresh immediately when no run, waits interval before second refresh, stops cleanly and returns 0;
- `favorites_due` before/at interval and after failed terminal run; loop survives a fetch failure (failed scheduled run recorded, no crash) and retries after interval;
- manual `refresh_favorites` always runs regardless of interval and stores trigger manual vs scheduled;
- CLI `refresh` uses patched load_token/client/db and prints JSON report without token, returns 0 on success and 1 on safe Yandex failure; `run` uses patched loop and returns 0 on KeyboardInterrupt; token never in stderr/stdout; invalid interval/trigger errors safe.

- [ ] **Step 2: Run tests and verify RED**

Run: `.venv/bin/python -m unittest discover -s worker -p 'test_yandex_favorites.py' -q`
Expected: FAIL missing loop/CLI.

- [ ] **Step 3: Implement scheduled loop and CLI**

Loop checks `should_stop`, calculates due via `favorites_due`, calls refresh, logs safe error code/summary on failure, sleeps bounded remaining wait respecting stop; CLI mirrors playlist monitor env/path conventions and reuses `load_token`, `UrllibTransport`, `YandexMusicClient`; catch `YandexMusicError`/`FavoritesSyncError`/ValueError and print safe messages without tokens.

- [ ] **Step 4: Run focused tests GREEN and full worker suite once**

Run: `.venv/bin/python -m unittest discover -s worker -p 'test_yandex_favorites.py' -q` and `.venv/bin/python -m unittest discover -s worker -p 'test_*.py' -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add worker/yandex_favorites.py worker/test_yandex_favorites.py
git commit -m "feat: add scheduled favorites refresh and CLI"
```

---

### Task 5: Documentation and full verification

**Files:**
- Create: `docs/yandex-favorites.md`
- Modify: `docs/yandex-music-client.md`, `docs/yandex-playlist-monitor.md`, `docs/architecture.md`, `docs/current-state.md`, `docs/deployment.md`, `README.md`, `worker/README.md`

**Interfaces:**
- Documentation covers snapshot model, diff rules, sync tables/migration 0006, interruption fence/stale recovery, manual refresh/scheduled run CLI, env variables and no-delete local files guarantee.

- [ ] **Step 1: Update docs**

Create `docs/yandex-favorites.md`; update references, current state, architecture, deployment/migration note, README docs list and worker README. State explicitly that matching (#17), acquisition (#18) and API/job scheduler (#19) are not implemented yet. English, no em/en dashes, no secrets.

- [ ] **Step 2: Run full verification**

Run:
```bash
.venv/bin/python -m ruff check .
.venv/bin/python -m pytest -q
.venv/bin/python -m unittest discover -s worker -p 'test_*.py' -q
git diff --check
```
Expected: ruff clean, all pytest pass, worker tests OK, diff check clean.

- [ ] **Step 3: Commit**

```bash
git add docs/yandex-favorites.md docs/yandex-music-client.md docs/yandex-playlist-monitor.md docs/architecture.md docs/current-state.md docs/deployment.md README.md worker/README.md
git commit -m "docs: document Yandex favorites snapshot engine"
```
