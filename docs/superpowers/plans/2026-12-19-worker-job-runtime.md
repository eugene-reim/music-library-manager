# Worker Job Runtime Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make worker imports and review commands durable across timeout, interruption and restart with one persisted SQLite job runtime, retries with backoff/Retry-After, idempotent file handling, worker heartbeat and API health visibility.

**Architecture:** Extend the existing `jobs` tables with a generic `worker/job_runtime.py` used by both review and ingest jobs. The watcher enqueues stable inbox files as `ingest.process` jobs, records durable file move intents, reconciles interrupted work on startup, and runs jobs with lease renewal via a heartbeat thread. Migration `0005_worker_runtime` adds heartbeat storage and active ingest deduplication; `/api/v1/health` exposes worker status and last successful job.

**Tech Stack:** Python 3.12+, SQLite WAL, Alembic, FastAPI/Pydantic, unittest/pytest, ruff.

**Spec:** `docs/superpowers/specs/2026-12-19-worker-job-runtime-design.md`

## Global Constraints

- No automatic deletion or quarantine of a file only because attempts were exhausted; source stays in `inbox` and the job becomes terminal with a safe error.
- No host absolute paths, job payloads, tokens or raw errors in health responses, audit or logs.
- Existing single-worker lock `catalog-worker.lock` remains; startup recovery only runs after acquiring the lock.
- Keep existing review API/review workflow contract and existing no-overwrite safe move behavior.
- Schema changes require migration `0005_worker_runtime`, worker schema version 6 and migration tests for fresh, existing and downgrade paths.
- Normal handling outcomes (imported, duplicate, metadata review, quarantine) finalize jobs as succeeded and update last-success health data.
- Include no music binaries or databases in git; docs/comments/commits in English; no em or en dashes in repository files; Russian chat.
- Verification commands: `.venv/bin/python -m ruff check .`, `.venv/bin/python -m pytest -q`, `.venv/bin/python -m unittest discover -s worker -p 'test_*.py' -q`, `git diff --check`.

## Review Focus

1. Crash between a physical ingest move and history commit: task 5 tests rollback to inbox and retry without duplicate library files or catalog rows.
2. Heartbeat thread renewing the wrong or stopped worker's lease: task 3 and task 5 test lease renewal ownership, thread stop/join and stopped-to-offline health.
3. Malformed, past or oversized `Retry-After`: task 2 tests seconds, HTTP date, past/invalid fallback and 86400 second cap.
4. Legacy or review-created active ingest jobs bypassing snapshot uniqueness: task 2 and task 5 test payload-path blocking, migration duplicate cancellation and snapshot identity from review finalization.
5. Interrupted unexpired lease and review move intent reconciled more than once or after restart: task 5 and task 6 test startup recovery, due retry and idempotent finalization.

---

### Task 1: Migration 0005 and worker schema

**Files:**
- Create: `backend/migrations/versions/0005_worker_runtime.py`
- Modify: `worker/catalog_core.py` (`SCHEMA_VERSION`, jobs schema string)
- Create: `tests/backend/test_migration_v5.py`
- Modify: `tests/backend/test_migration_v2.py`, `tests/backend/test_migration_v3.py`, `tests/backend/test_migration_v4.py`, `tests/backend/test_migrations.py` (head version assertions)

**Interfaces:**
- Produces table `worker_heartbeats(worker_id TEXT PRIMARY KEY, started_at TEXT NOT NULL, heartbeat_at TEXT NOT NULL, status TEXT NOT NULL, current_job_id TEXT, current_job_type TEXT, last_success_job_id TEXT, last_success_job_type TEXT, last_success_at TEXT, last_error_code TEXT, last_error_summary TEXT, updated_at TEXT NOT NULL)`.
- Produces index `uq_jobs_active_ingest_snapshot` on `jobs(entity_id) WHERE type='ingest.process' AND status IN ('queued','running','failed_retryable')`.
- Produces `SCHEMA_VERSION = 6` in `worker/catalog_core.py`.

- [ ] **Step 1: Write migration tests**

Add `tests/backend/test_migration_v5.py`:
- fresh `alembic upgrade head` has `worker_heartbeats`, `uq_jobs_active_ingest_snapshot` and `alembic_version == '0005_worker_runtime'`;
- upgrade from `0004_review_workflow`: insert two active `ingest.process` jobs with same `entity_id` and one different; after upgrade oldest same `entity_id` stays active, duplicate becomes `cancelled` with `error_code='migration_duplicate'`, different stays active, job rows are not deleted;
- downgrade to `0004_review_workflow` drops only `worker_heartbeats` and the index while preserving domain tables and job rows;
- worker `CatalogDB(path)` creates heartbeat table/index and reports schema version 6.

- [ ] **Step 2: Run migration tests and verify they fail**

Run: `.venv/bin/python -m pytest tests/backend/test_migration_v5.py -q`
Expected: FAIL because revision `0005_worker_runtime` does not exist.

- [ ] **Step 3: Implement migration and schema**

Create `backend/migrations/versions/0005_worker_runtime.py` with `revision = "0005_worker_runtime"`, `down_revision = "0004_review_workflow"`. Upgrade uses `CREATE TABLE IF NOT EXISTS`, cancels duplicate active ingest rows per `entity_id` keeping the oldest by `created_at, id` and recording safe `migration_duplicate` error and `cancelled` event, then creates the partial unique index. Downgrade drops the index then table. Add table/index SQL to `worker/catalog_core.py` jobs schema and set `SCHEMA_VERSION = 6`. Update old head assertions from `0004_review_workflow` to `0005_worker_runtime`.

- [ ] **Step 4: Run tests**

Run: `.venv/bin/python -m pytest tests/backend/test_migration_v5.py tests/backend/test_migrations.py tests/backend/test_migration_v2.py tests/backend/test_migration_v3.py tests/backend/test_migration_v4.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/migrations/versions/0005_worker_runtime.py worker/catalog_core.py tests/backend/test_migration_v5.py tests/backend/test_migration_v2.py tests/backend/test_migration_v3.py tests/backend/test_migration_v4.py tests/backend/test_migrations.py
git commit -m "feat: add worker runtime migration and heartbeat schema"
```

---

### Task 2: Generic persisted job runtime core

**Files:**
- Create: `worker/job_runtime.py`
- Create: `worker/test_job_runtime.py`

**Interfaces:**
- Produces `RetryPolicy(max_attempts: int, base_delay_seconds: int, max_delay_seconds: int)`, `DEFAULT_POLICIES = {'ingest.process': RetryPolicy(5, 30, 3600), 'review.apply': RetryPolicy(3, 5, 300)}`, `policy_for(job_type: str, env: Mapping[str, str] | None = None) -> RetryPolicy`.
- Produces `parse_retry_after(value: str | int | None, now: str | None = None) -> int | None` and `calculate_retry_delay(attempt_count: int, policy: RetryPolicy, retry_after: int | None = None, rng: Callable[[], float] | None = None) -> int`.
- Produces `RetryableJobError(code: str, summary: str, retry_after: int | None = None)` and `TerminalJobError(code: str, summary: str)`.
- Produces `ingest_snapshot_identity(inbox_path: str, size: int, mtime_ns: int) -> str`, `insert_ingest_job(db, *, inbox_path: str, size: int | None, mtime_ns: int | None, review_id: int | None = None, source: str | None = None, now: str | None = None) -> str` (no commit, caller transaction), `enqueue_ingest_job(db, *, inbox_path: str, size: int, mtime_ns: int, review_id: int | None = None, source: str | None = None, now: str | None = None) -> str | None`.
- Produces `claim_next_job(db, worker_id: str, *, job_types: tuple[str, ...] = ('review.apply', 'ingest.process'), lease_seconds: int | None = None, now: str | None = None) -> dict | None`, `promote_due_jobs(db, *, now: str | None = None) -> list[str]`, `load_job(db, job_id: str) -> dict | None`.
- Produces `finish_job_success(db, job_id: str, worker_id: str, result: dict, *, now: str | None = None, audit: dict | None = None, update_last_success: bool = True) -> dict` (no begin/commit, caller transaction), `fail_job(db, job_id: str, worker_id: str, error_code: str, error_summary: str, *, retryable: bool = False, retry_after: int | None = None, now: str | None = None, audit: dict | None = None, terminal_callback: Callable | None = None, clear_result: bool = False) -> dict`.
- Produces `recover_expired_jobs(db, *, now: str | None = None, startup: bool = False) -> list[dict]`; skips jobs whose `result.step == 'moving'` so specific reconcilers run first.

- [ ] **Step 1: Write failing runtime tests**

In `worker/test_job_runtime.py` cover:
- `parse_retry_after`: `'60' -> 60`, HTTP date 90 seconds in future -> 90, past/invalid/zero/negative -> None, huge -> 86400.
- `calculate_retry_delay`: attempt 1/2/3 with base 30 gives 30/60/120 with `rng=lambda: 0.0`, jitter bounded with `rng=lambda: 1.0`, cap at max delay, positive retry_after bypasses exponential and max delay.
- `enqueue_ingest_job`: creates one queued job with snapshot entity id, payload logical path and max_attempts 5; second call same snapshot returns None; active legacy job with payload `{"inbox_path": "inbox/a.flac"}` blocks new snapshot job; terminal same snapshot blocks automatic enqueue.
- `claim_next_job`: two concurrent `CatalogDB` connections claiming from same queued job yield one claim, attempt_count 1, one running attempt and claimed event; failed_retryable job not claimable before due; `promote_due_jobs` moves only due job to queued with retry_ready event.
- `fail_job`: attempt 1 retryable -> failed_retryable, next_run_at, failed_retryable attempt, retry_scheduled event and safe audit; max attempts -> failed_terminal, finished_at, failed attempt/event; permanent failure with retryable False -> terminal immediately; terminal_callback runs inside transaction; clear_result clears result_json; matching heartbeat row gets safe last_error_code/last_error_summary without clearing last_success fields.
- `finish_job_success`: succeeds job/attempt/event/audit and updates existing heartbeat last_success fields; another worker heartbeat not updated.
- `recover_expired_jobs`: expired running job -> interrupted attempt with lease_expired, retryable while attempts remain and terminal when exhausted; startup=True recovers unexpired running job too; running job with step moving is skipped.

- [ ] **Step 2: Run tests and verify failure**

Run: `.venv/bin/python -m unittest discover -s worker -p 'test_job_runtime.py' -v`
Expected: FAIL importing `job_runtime`.

- [ ] **Step 3: Implement `worker/job_runtime.py`**

Use `catalog_core.now_iso` / `datetime` parsing, `BEGIN IMMEDIATE` for transitions, JSON-safe safe audit details, `uuid4` job ids `job_<hex>`, truncate stored safe summaries to 500 characters. Import only stdlib and `catalog_core`. Keep `insert_ingest_job` non-committing for review finalization; `enqueue_ingest_job` wraps its own transaction. `fail_job` computes retry delay with `policy_for(job['type'])` and respects `retry_after`, stores `error_code`, `error_summary`, `next_run_at`; it updates job/attempt/events/audit atomically and updates safe last error fields on the matching `worker_heartbeats` row without clearing last success. `recover_expired_jobs` closes open running attempts as `interrupted`; `finish_job_success` updates `worker_heartbeats` only for the matching `worker_id`.

- [ ] **Step 4: Run tests**

Run: `.venv/bin/python -m unittest discover -s worker -p 'test_job_runtime.py' -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add worker/job_runtime.py worker/test_job_runtime.py
git commit -m "feat: add persisted job runtime with retry and lease recovery"
```

---

### Task 3: Heartbeat runtime and API health visibility

**Files:**
- Modify: `worker/job_runtime.py`
- Modify: `worker/test_job_runtime.py`
- Modify: `backend/schemas.py`, `backend/config.py`, `backend/api/v1.py`
- Create: `tests/backend/test_worker_health.py`
- Modify: `tests/backend/test_api.py`

**Interfaces:**
- Produces `worker_id_from_env() -> str`, `lease_seconds_from_env() -> int`, `heartbeat_seconds_from_env() -> int`.
- Produces `register_worker(db, worker_id: str, *, now: str | None = None) -> None`, `refresh_worker(db, worker_id: str, *, status: str = 'idle', current_job_id: str | None = None, current_job_type: str | None = None, lease_seconds: int | None = None, now: str | None = None) -> None` (renews `lease_until` for the worker's current running job and open attempt), `mark_worker_stopped(db, worker_id: str, *, now: str | None = None) -> None`.
- Produces `HeartbeatThread(threading.Thread)` initialized with `(db_path: str, worker_id: str, *, interval_seconds: float | None = None, lease_seconds: int | None = None)`, methods `set_current_job(job_id: str | None, job_type: str | None) -> None`, `stop() -> None`; daemon thread uses its own SQLite connection with busy timeout, refreshes heartbeat and lease, and joins cleanly.
- Produces `WorkerHealthResponse` Pydantic model with `status: Literal['ready','busy','stale','offline']`, optional `worker_id`, `heartbeat_at`, `current_job_id`, `current_job_type`, `last_success_job_id`, `last_success_job_type`, `last_success_at`; add `worker: WorkerHealthResponse` to `HealthResponse` and `HealthErrorResponse`.
- Produces `Settings.worker_stale_seconds: int = Field(default=300, ge=1)` (env `MLM_WORKER_STALE_SECONDS`).

- [ ] **Step 1: Write failing heartbeat and API tests**

Add runtime tests:
- `register_worker` inserts idle row; `refresh_worker` updates heartbeat, current job and extends lease/attempt lease only for running job owned by that worker; another worker's job lease unchanged.
- `mark_worker_stopped` sets stopped and clears current job; restarted registration preserves last_success fields and clears stopped state.
- `HeartbeatThread` with interval 0.05 refreshes heartbeat and renews lease while current job is set, then stop/join exits and no writes occur after stop.

Add `tests/backend/test_worker_health.py` using `create_app` and a manually created heartbeat table in the test database:
- fresh idle heartbeat -> `worker.status == 'ready'`, exposes last_success fields;
- fresh running current job -> `busy`;
- old heartbeat beyond `MLM_WORKER_STALE_SECONDS` -> `stale`;
- fresh stopped row -> `offline`;
- no row and missing heartbeat table -> `offline` with null fields;
- health with database unavailable remains 503 and includes worker offline;
- response contains no paths/payloads.
Update `tests/backend/test_api.py` exact health JSON expectations to include worker offline object; verify `WorkerHealthResponse` in OpenAPI schemas.

- [ ] **Step 2: Run tests and verify failure**

Run: `.venv/bin/python -m unittest discover -s worker -p 'test_job_runtime.py' -q` and `.venv/bin/python -m pytest tests/backend/test_worker_health.py tests/backend/test_api.py -q`
Expected: FAIL on missing heartbeat functions/model fields.

- [ ] **Step 3: Implement heartbeat functions/thread and health endpoint**

HeartbeatThread uses `threading.Event`, handles `sqlite3.OperationalError` by skipping one tick without crashing, and exposes no host path in health. Add `_worker_health(db, stale_seconds)` in `backend/api/v1.py` using parameterized `SELECT * FROM worker_heartbeats ORDER BY heartbeat_at DESC, updated_at DESC, worker_id LIMIT 1`, catching SQLAlchemyError and rolling back safely, parsing ISO timestamps in UTC and returning offline on absent/stopped rows, stale when older than threshold, busy with current job, else ready.

- [ ] **Step 4: Run tests**

Run: `.venv/bin/python -m unittest discover -s worker -p 'test_job_runtime.py' -q` and `.venv/bin/python -m pytest tests/backend/test_worker_health.py tests/backend/test_api.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add worker/job_runtime.py worker/test_job_runtime.py backend/schemas.py backend/config.py backend/api/v1.py tests/backend/test_worker_health.py tests/backend/test_api.py
git commit -m "feat: report worker heartbeat and last successful job in health API"
```

---

### Task 4: MusicBrainz transient failures and ingest outcomes

**Files:**
- Modify: `worker/watch_inbox.py`
- Modify: `worker/library_import.py`
- Modify: `worker/test_watch_inbox_metadata.py`
- Modify: `worker/test_library_import.py`
- Create: `worker/test_musicbrainz_retry.py`

**Interfaces:**
- Produces `MusicBrainzUnavailable(message: str, retry_after: int | None = None)`.
- Produces `musicbrainz_lookup(title: str, artist: str, duration: float) -> list[dict]` making one request per attempt with 1.1 second rate spacing, raising `MusicBrainzUnavailable` for 429/5xx/network/timeout and returning `[]` for 400.
- Produces `process_file(path, db, duplicate_config=None, move_intent=None) -> dict` where `move_intent` is `Callable[[Path, Path, str, dict | None], None]`; returns safe outcome dict with `outcome` and optional `review_id`, `recording_id`, `file_id`, `library_path`.
- Produces `quarantine_file(..., move_intent=None)` using shared `safe_move` and invoking move_intent before moving; `import_to_library(source, meta, library_root, before_move=None)` invokes `before_move(source, destination, 'library', None)` before `safe_move`.
- `process_file` raises `RetryableJobError('upstream_unavailable', 'MusicBrainz temporarily unavailable.', retry_after=...)` on `MusicBrainzUnavailable`.

- [ ] **Step 1: Write failing tests**

`worker/test_musicbrainz_retry.py` mocks `urllib.request.urlopen`:
- HTTP 429 with `Retry-After: 45` raises `MusicBrainzUnavailable` with `retry_after == 45`;
- HTTP 503/502/500 without header and HTTP date header parse correctly;
- timeout/URLError raises retryable `MusicBrainzUnavailable`;
- HTTP 400 returns `[]`;
- only one HTTP request per lookup call (no hidden multi-attempt loop except rate spacing wait).
- Process file with MusicBrainz unavailable leaves file untouched in inbox, no review/catalog/history rows and raises `RetryableJobError` with safe message and retry_after.
- Successful/duplicate/metadata review/quarantine process_file calls return outcome dict with expected outcome code and identifiers.
- `library_import.import_to_library` invokes `before_move` once with source, chosen destination and `'library'` before the move; on callback exception file stays inbox and library untouched.

- [ ] **Step 2: Run tests and verify failure**

Run: `.venv/bin/python -m unittest discover -s worker -p 'test_musicbrainz_retry.py' -q`
Expected: FAIL on missing `retry_after` and `RetryableJobError`.

- [ ] **Step 3: Implement classification, outcomes and move callback**

Replace hidden retry sleeps in `musicbrainz_lookup` with single request plus existing rate-limit spacing wait; parse `Retry-After` using `job_runtime.parse_retry_after`; remove `_seen.pop` retry path from `process_file` and raise `RetryableJobError`. Return outcome dicts from every process_file branch, including quarantine reasons, duplicate outcomes, metadata review, version collisions, import failures and imported/imported_manual identifiers. Replace `shutil.move` in `quarantine_file` with `safe_move` and wire `move_intent`/`before_move` callbacks. Update watch metadata test for the new raise behavior and fake import signature accepting `before_move=None`.

- [ ] **Step 4: Run tests**

Run: `.venv/bin/python -m unittest discover -s worker -p 'test_musicbrainz_retry.py' -q && .venv/bin/python -m unittest discover -s worker -p 'test_watch_inbox_metadata.py' -q && .venv/bin/python -m unittest discover -s worker -p 'test_library_import.py' -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add worker/watch_inbox.py worker/library_import.py worker/test_watch_inbox_metadata.py worker/test_library_import.py worker/test_musicbrainz_retry.py
git commit -m "feat: classify transient MusicBrainz failures and record ingest outcomes"
```

---

### Task 5: Ingest jobs, move intent reconciliation and worker loop

**Files:**
- Modify: `worker/job_runtime.py` (add `record_move_intent`, `requeue_job_immediately`)
- Modify: `worker/watch_inbox.py`
- Create: `worker/test_worker_loop.py`
- Modify: `worker/test_job_runtime.py` (intent/requeue helpers)

**Interfaces:**
- Produces `record_move_intent(db, job_id: str, worker_id: str, intent: dict, *, now: str | None = None) -> None` and `requeue_job_immediately(db, job_id: str, worker_id: str, error_code: str, error_summary: str, *, now: str | None = None) -> dict`.
- Produces `enqueue_ready_files(db, paths, inbox_root: Path, *, now: str | None = None) -> list[str]`.
- Produces `reconcile_ingest_moves(db, *, inbox_root: Path, library_root: Path, quarantine_root: Path, now: str | None = None, only_due: bool = False) -> list[dict]`.
- Produces `process_ingest_job(db, job_id: str, worker_id: str, *, inbox_root: Path, library_root: Path, quarantine_root: Path, duplicate_config=None, now: str | None = None) -> dict`.
- Produces `recover_worker_state(db, *, worker_id: str, inbox_root: Path, library_root: Path, quarantine_root: Path, now: str | None = None) -> dict`.
- Produces `run_worker_iteration(db, *, worker_id: str, inbox_root: Path, library_root: Path, quarantine_root: Path, ready_paths=None, now: str | None = None, max_jobs: int = 20, heartbeat=None) -> dict`.
- Produces `run_worker_loop(db, *, worker_id: str, inbox_root: Path, library_root: Path, quarantine_root: Path, stop_event: threading.Event, heartbeat=None, now_fn=None) -> None`.

- [ ] **Step 1: Write failing loop/job tests**

Add job_runtime tests for `record_move_intent` owning worker check/event and `requeue_job_immediately` clearing result, closing attempt as interrupted? (attempt remains failed_retryable with error rollback) and status queued with no next run delay.

In `worker/test_worker_loop.py` with temp inbox/library/quarantine/database and existing audio mocks:
- stable file enqueues one `ingest.process` job with snapshot entity id, logical payload and no absolute path; second iteration for same unchanged file adds no additional job; changed mtime creates new snapshot job;
- transient MusicBrainz 429/Retry-After 60 during iteration: job failed_retryable, attempt_count 1, next_run_at now+60, file in inbox untouched, zero catalog/review rows; before due no claim; at due iteration succeeds, job succeeded, exactly one recording and file row, heartbeat last_success_job fields updated;
- timeout transient behaves the same; exhausted attempts mark job failed_terminal, file remains inbox, watcher does not auto-enqueue same snapshot again;
- startup recovery `recover_worker_state`: running job with unexpired lease from old worker is interrupted/retryable immediately, preserves attempts, source intact; new worker retries and succeeds;
- repeated job after history: simulate crash after process_file history commit by making `finish_job_success` raise once; next startup reconcile finds source missing and history present, marks job succeeded without second move or duplicate rows;
- ingest move intent rollback: running job has intent moving to library/quarantine path where destination exists, source missing, no history; `reconcile_ingest_moves` moves destination back to inbox, removes generated `.reason.json` for quarantine rollback, clears intent and requeues immediately; next iteration processes once;
- both source and destination exist or neither exists with intent -> failed_terminal `reconcile_required`, files untouched;
- normal quarantine outcome (`metadata_review` or duplicate) -> job succeeded outcome code and last success updated;
- unexpected handler exception quarantines source as `internal_error` and fails job terminal once;
- legacy active ingest job with payload logical path blocks watcher enqueue;
- HeartbeatThread integration: long handler simulated with mocked `process_file` sleeping > interval keeps heartbeat fresh and lease extended; stopped state after loop exit.

- [ ] **Step 2: Run tests and verify failure**

Run: `.venv/bin/python -m unittest discover -s worker -p 'test_worker_loop.py' -q`
Expected: FAIL on missing ingest job handler/functions.

- [ ] **Step 3: Implement ingest job lifecycle and watcher loop**

Add logical path mapping (`inbox/`, `library/`, `quarantine/`) with path traversal rejection; resolve legacy review payloads `inbox/<name>`. Build `reconcile_ingest_moves` rules from spec: history/review completion check, rollback destination to source, ambiguous both/neither terminal. `process_ingest_job` validates ownership/status, snapshot, history, invokes `process_file` with move intent recorder, maps `RetryableJobError`/`TerminalJobError`/unexpected exceptions, finalizes success result in a transaction with generic audit. `run_worker_iteration` runs due promotion, review/ingest reconciliation (lazy import existing `reconcile_review_jobs` without new kwargs until Task 6 extends it), expired recovery, ready enqueue, bounded claim dispatch; update heartbeat current job around handler and cleanup empty dirs. `run_worker_loop` respects stop_event, refreshes heartbeat idle, sleeps in short increments. Update watch_inbox main after lock acquisition to register worker, start HeartbeatThread, install SIGTERM/SIGINT stop flag, `recover_worker_state`, run loop, finally mark stopped and stop/join heartbeat.

- [ ] **Step 4: Run tests**

Run: `.venv/bin/python -m unittest discover -s worker -p 'test_worker_loop.py' -q && .venv/bin/python -m unittest discover -s worker -p 'test_job_runtime.py' -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add worker/job_runtime.py worker/watch_inbox.py worker/test_worker_loop.py worker/test_job_runtime.py
git commit -m "feat: persist ingest jobs with move intent recovery and worker heartbeat"
```

---

### Task 6: Review worker on shared runtime

**Files:**
- Modify: `worker/review_worker.py`
- Modify: `worker/test_review_worker.py`

**Interfaces:**
- `claim_review_job(db, worker_id='worker-1', lease_seconds=300, now=None)` delegates to `job_runtime.claim_next_job(..., job_types=('review.apply',))`.
- `_finish_job_success` delegates to `job_runtime.finish_job_success` inside caller transaction with review audit action/entity.
- `_fail_job` delegates to `job_runtime.fail_job` with audit and optional `retryable`, `retry_after`, `terminal_callback`.
- `_finalize_move_result` uses `job_runtime.insert_ingest_job` with destination `inbox/<name>`, size and mtime_ns from destination file, review_id and source `review.apply`.
- `reconcile_review_jobs(db, inbox_dir=None, quarantine_dir=None, *, now=None, only_due=False)` reconciles running and failed_retryable jobs with move intent; default `only_due=False` keeps existing tests; when `only_due=True`, selects running lease expired or failed_retryable next_run_at due.

- [ ] **Step 1: Write failing tests**

Add review tests:
- approve/requeue finalizes success through shared runtime and creates ingest job with snapshot `entity_id` matching destination stat, payload logical path and review source; no host absolute path;
- `apply_failed` schedules retryable job with backoff without changing review; due retry succeeds and applies once;
- `reconcile_required` schedules retryable while keeping move intent, then reconcile finalizes job success without second file move and without duplicate history/ingest job;
- move failure schedules retryable while attempts remain and keeps review queued with intent; due reconcile attempts move; exhausted attempts mark review failed and job failed_terminal;
- stale/duplicate/missing-file errors remain terminal and do not retry;
- lease expiry with review move intent reconciles exactly once; expired job without move intent retries with persisted attempt count;
- existing review workflow tests still pass with shared runtime.

- [ ] **Step 2: Run tests and verify failure**

Run: `.venv/bin/python -m unittest discover -s worker -p 'test_review_worker.py' -q`
Expected: FAIL on retry behavior and ingest snapshot identity assertions.

- [ ] **Step 3: Refactor review_worker to shared runtime**

Replace private claim/success/fail SQL with `job_runtime` calls while preserving transaction boundaries and review state transitions. Keep terminal client conflicts permanent. Route transient `apply_failed`, `move_failed` (while attempts remain), and `reconcile_required` through `fail_job(retryable=True)` without marking review failed until terminal; terminal callback/handler calls `_fail_claimed_review` behavior. Update reconcile move failure to schedule retryable or terminal based on remaining attempts, finalize success once and clear move intent. Update `watch_inbox.run_worker_iteration` and `recover_worker_state` to pass `only_due=True` for periodic reconciliation and `only_due=False` on startup. Ensure no absolute paths in audit/result/history and job result uses logical paths.

- [ ] **Step 4: Run tests**

Run: `.venv/bin/python -m unittest discover -s worker -p 'test_review_worker.py' -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add worker/review_worker.py worker/test_review_worker.py
git commit -m "feat: move review jobs onto shared retry and lease runtime"
```

---

### Task 7: Documentation and full verification

**Files:**
- Create: `docs/job-runtime.md`
- Modify: `docs/review-workflow.md`, `docs/metadata-pipeline.md`, `docs/architecture.md`, `docs/current-state.md`, `docs/deployment.md`, `README.md`, `worker/README.md`, `backend/README.md`

**Interfaces:**
- Produces documentation of job statuses, retry/backoff/Retry-After rules, env variables `MUSIC_JOB_LEASE_SECONDS`, `MUSIC_WORKER_ID`, `MUSIC_WORKER_HEARTBEAT_SECONDS`, `MUSIC_INGEST_MAX_ATTEMPTS`, `MUSIC_REVIEW_MAX_ATTEMPTS`, `MLM_WORKER_STALE_SECONDS`, heartbeat/health schema, ingest move intent rollback, startup recovery and migration 0005.

- [ ] **Step 1: Update docs**

Document job runtime contract in `docs/job-runtime.md`; update metadata pipeline (persistent MusicBrainz retry, file stays inbox), review workflow (shared retry runtime and reconcile), architecture (heartbeat, main loop dispatch), current-state (features), deployment (worker heartbeat env and health field), worker/README (pipeline jobs/heartbeat/lock), backend/README (health response worker fields). Update README documentation list. Use English and no em/en dashes.

- [ ] **Step 2: Run full verification**

Run:
```bash
.venv/bin/python -m ruff check .
.venv/bin/python -m pytest -q
.venv/bin/python -m unittest discover -s worker -p 'test_*.py' -q
git diff --check
```
Expected: ruff clean, all pytest pass, all worker tests OK, diff check clean.

- [ ] **Step 3: Commit**

```bash
git add docs/job-runtime.md docs/review-workflow.md docs/metadata-pipeline.md docs/architecture.md docs/current-state.md docs/deployment.md README.md worker/README.md backend/README.md
git commit -m "docs: document worker job runtime and health contract"
```
