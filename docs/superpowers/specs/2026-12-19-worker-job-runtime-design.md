# Worker Job Runtime Design

## Status

Draft for approval before the implementation plan.

## Intent

Make long-running worker work recoverable across crashes, restarts and temporary upstream failures without losing files, duplicating catalog rows or presenting stale worker state as healthy.

Issue #14 acceptance:

- Retry and backoff are persisted with attempt counts.
- A repeated job does not duplicate files or catalog rows.
- Upstream 429/5xx responses pause and resume without losing files.
- Worker health and the last successful job are visible to the API.
- Failure tests cover timeout, interruption and restart.

## Goals

- One persisted job runtime for both `review.apply` commands created by the API and `ingest.process` work for files in `inbox`.
- Atomic claim with lease, attempt tracking per attempt, retry scheduling with exponential backoff and jitter, `Retry-After` support and recovery of expired leases.
- Persistent retry state survives worker restart. A MusicBrainz 429/5xx response or timeout leaves the source file untouched in `inbox` and schedules the ingest job for a later attempt.
- Repeated or reconciled jobs never duplicate inbox moves, library files or catalog rows.
- Worker heartbeat and last successful job metadata are stored in SQLite and exposed in `GET /api/v1/health`.
- The worker main loop registers/updates heartbeat, reconciles interrupted work on startup, enqueues ready inbox files, promotes due retries, claims jobs and dispatches both supported job types.

## Non-goals

- Full `/api/v1/jobs` list/detail endpoints, manual retry API and jobs UI. The schema values needed for future manual retry (`retry_of_job_id`) remain supported, but the endpoint is a separate task.
- `quality.apply` file movement and `quality.scan` or Yandex sync jobs. The runtime is generic, but only `review.apply` and `ingest.process` handlers are implemented now.
- Multithreaded or multi-host worker pools. Atomic SQLite claim and lease semantics are preserved so multiple processes can compete safely, while the existing single-worker lock remains in use.
- Automatic deletion or quarantine of a file only because attempts were exhausted. The source file stays in `inbox` and the job becomes terminal with a safe error.
- Rewriting all existing ingest database helpers to commit in one transaction with job completion. Existing helper commits stay as they are; durable move intent plus history/review reconciliation closes the crash window described below.
- Downloads of cover art, changes to MusicBrainz matching rules or changes to library path/tag rules.
- Serving host absolute paths, job payloads, tokens or error internals through health responses or logs.

## Approaches considered

### 1. Unified persisted job queue for ingest and review (chosen)

Both API review commands and inbox processing use the existing `jobs`, `job_attempts` and `job_events` tables. A shared runtime module owns claims, leases, backoff, `Retry-After`, lease recovery and success/failure finalization. `watch_inbox.py` enqueues files as `ingest.process` jobs and the main loop dispatches both job types.

Why chosen: one retry/idempotency mechanism, persisted status and attempts for every long operation, recoverability after restart and alignment with the target architecture in `docs/architecture.md` and `docs/api-contracts.md`. Cost: the main worker loop changes and existing tests need to run through jobs where useful.

### 2. Separate inbox retry table plus review-only hardening

Keep direct inbox processing and add a small inbox retry table for MusicBrainz failures; harden only review jobs.

Not chosen: two retry systems with different semantics and visibility, and inbox work still has no shared persistent job status.

## Architecture and components

- `worker/job_runtime.py` (new): generic persisted job runtime, retry policy and backoff calculations, `Retry-After` parsing, claim/promote/recover/fail/complete helpers, worker heartbeat helpers.
- `worker/watch_inbox.py`: enqueue stable inbox files as `ingest.process` jobs, process claimed `ingest.process` jobs through the existing `process_file` business logic, run the main loop heartbeat and dispatch review jobs via `worker/review_worker.py`.
- `worker/review_worker.py`: use the shared runtime for claim/retry/lease/failure/success helpers while preserving review-specific state transitions, move intent, no-overwrite moves and reconciliation.
- `worker/metadata_pipeline.py`/`worker/watch_inbox.py`: MusicBrainz lookup classifies transient 429/5xx and network timeout failures with optional `Retry-After`; it no longer hides the failure behind in-process retry sleeps.
- `backend/api/v1.py` and `backend/schemas.py`: extend health response with safe worker summary and last successful job fields.
- `backend/migrations/versions/0005_worker_runtime.py` (new) and `worker/catalog_core.py`: `worker_heartbeats` table and unique active ingest job index; worker schema version becomes 6.

## Data model

Migration `0005_worker_runtime` revises `0004_review_workflow`.

### `worker_heartbeats`

One row per `worker_id`:

- `worker_id TEXT PRIMARY KEY`
- `started_at TEXT NOT NULL`
- `heartbeat_at TEXT NOT NULL`
- `status TEXT NOT NULL` (`idle`, `running`, `stopped`)
- `current_job_id TEXT`
- `current_job_type TEXT`
- `last_success_job_id TEXT`
- `last_success_job_type TEXT`
- `last_success_at TEXT`
- `last_error_code TEXT`
- `last_error_summary TEXT`
- `updated_at TEXT NOT NULL`

Only safe identifiers, timestamps and short safe summaries are stored. No paths, payloads, tokens or exception details.

### Ingest job identity

`ingest.process` jobs use:

- `entity_type = 'inbox_file'`
- `entity_id = 'inbox/<relative_path>|<size>|<mtime_ns>'` for watcher-created jobs, based on the stable file snapshot.
- payload containing only the logical path `inbox/<relative_path>`, `size`, `mtime_ns` and optional `review_id`/`source`.
- A partial unique index `uq_jobs_active_ingest_snapshot` on `jobs(entity_id)` where `type='ingest.process'` and `status IN ('queued', 'running', 'failed_retryable')` prevents two active jobs for the same snapshot.

Jobs previously created by `review.apply` use the same logical payload shape and include destination size and mtime in `entity_id` and payload. Legacy queued `ingest.process` rows without snapshot fields remain processable by resolving only the logical path.

A terminal ingest job for a snapshot prevents the watcher from automatically enqueueing the same unchanged file again; a changed file gets a new snapshot identity. Future manual retry can create a new job linked with `retry_of_job_id`.

Legacy active `ingest.process` rows can lack snapshot fields or share `entity_id`. Before creating the unique index, migration cancels duplicate active rows sharing `entity_id`, keeping the oldest and recording `error_code='migration_duplicate'` with a safe summary. Watcher enqueue checks both active snapshot jobs and any active `ingest.process` job whose payload logical `inbox_path` matches the file, so a legacy job and a new snapshot job cannot both be active for one path. Legacy jobs without snapshot fields are processed without snapshot equality checks.

## Job lifecycle

Statuses use the existing values: `queued`, `running`, `succeeded`, `failed_retryable`, `failed_terminal`, `cancelled`.

1. Create job as `queued` with `max_attempts` from the job type policy.
2. Claim atomically under `BEGIN IMMEDIATE`: only `queued` jobs whose `next_run_at` is empty or due. Set `running`, `worker_id`, `lease_until`, increment `attempt_count`, set `started_at` on first claim, insert `job_attempts` row and `claimed` event.
3. Handler executes. Terminal success writes domain changes where applicable and job success, attempt success, `completed` event, audit and heartbeat last-success data in a short transaction.
4. Retryable failure while attempts remain: mark attempt `failed_retryable`, job `failed_retryable`, store safe `error_code`/`error_summary`, compute `next_run_at`, clear lease, insert `retry_scheduled` event.
5. `promote_due_jobs` moves `failed_retryable` jobs with `next_run_at <= now` to `queued` and records `retry_ready`, so the contract status flow (`failed_retryable -> queued`) is observable.
6. Terminal failure: mark attempt and job `failed_terminal`, set `finished_at`, clear lease, record safe error and `failed` event. Exhausted attempts become `failed_terminal`.
7. Lease expiry: running jobs with `lease_until <= now` are treated as interrupted. The open attempt is closed as `interrupted` with `lease_expired`, and the job is scheduled as retryable if attempts remain or `failed_terminal` if exhausted. Review jobs and ingest jobs with a recorded move intent are reconciled against actual file locations before any retry so a file is never moved twice.
8. On worker startup, after acquiring the worker lock, the runtime immediately treats all `running` jobs left by a previous process as interrupted regardless of `lease_until`, closes their open attempts as `interrupted`, and reconciles their move intents before claiming new work. The lock proves no other worker can be using those rows. Periodic loop recovery only handles expired leases so future multi-process use does not steal an alive worker's lease.

### Normal outcomes versus failures

Expected handling outcomes such as imported, imported manual, duplicate exact, duplicate acoustic, metadata review, version collision, missing metadata and decode failure finalize the job as `succeeded` with a safe result containing the outcome code and optional review/recording/file identifiers. Quarantining a file is successful handling, not a technical failure, and updates `last_success_job_*`. Only technical errors, stale commands and missing changed sources fail the job. This keeps health's last-success value meaningful for processed files.

### Retry policy

Per job type defaults:

- `ingest.process`: `max_attempts=5`, base delay 30 seconds, maximum delay 3600 seconds.
- `review.apply`: `max_attempts=3`, base delay 5 seconds, maximum delay 300 seconds.

Without `Retry-After`, delay is `min(max_delay, base * 2^(attempt_count - 1))` plus bounded jitter. A valid positive server `Retry-After` (delta seconds or HTTP date relative to current UTC time, capped at 86400 seconds) replaces the calculated delay exactly and may exceed the type maximum delay; an invalid, zero or past value falls back to exponential delay. Errors classified as permanent (`stale_revision`, `invalid_job_payload`, `review_not_found`, `file_missing`, `source_changed`, `review_state_conflict`, `job_not_claimed`) go directly to `failed_terminal` and are not retried. Transient errors (`upstream_unavailable`, `timeout`, `lease_expired`, `move_failed`, `apply_failed`, `reconcile_required`, SQLite busy) use retry scheduling. Retry and lease configuration can be overridden by worker environment variables for operations and tests: `MUSIC_JOB_LEASE_SECONDS` (default 900), `MUSIC_INGEST_MAX_ATTEMPTS` (default 5), `MUSIC_REVIEW_MAX_ATTEMPTS` (default 3).

## Upstream failure behavior

`musicbrainz_lookup` keeps the existing one request per second rate spacing but stops performing long hidden retry loops:

- `429`, `500`, `502`, `503`, `504`: raise `MusicBrainzUnavailable` with a safe message and parsed `Retry-After` when present.
- Network errors and timeouts (`URLError`, `TimeoutError`, `OSError`): raise `MusicBrainzUnavailable` as retryable.
- `400`: keep existing empty-result behavior.

`process_file` maps this transient failure to a retryable job error with code `upstream_unavailable`. It leaves the file untouched in `inbox`, writes no catalog/review/import rows and does not advance `_seen` into an immediate loop. The job runtime persists failure, attempt count and `next_run_at`; after restart the job stays `failed_retryable` and is promoted when due. Once MusicBrainz resumes, the next attempt processes the same file and succeeds once.

If attempts are exhausted, the job becomes `failed_terminal` with a safe error; the file remains in `inbox` and is not deleted or quarantined automatically. The watcher does not auto-enqueue the same snapshot again, while an operator can inspect the terminal job.

## Idempotency rules and ingest move intent

- Ingest handler verifies the snapshot still matches before processing. If the file changed, it fails terminal with `source_changed` and leaves the new file for a new snapshot job.
- Every physical ingest file move (to `library` or `quarantine`) is preceded by a durable intent in `jobs.result_json`: step `moving`, logical source path, logical destination path, move kind (library or quarantine reason) and outcome metadata needed to identify the action. The intent is committed before the filesystem move.
- After the move, existing domain writes (history, review, catalog) continue committing through current helpers; job finalization commits after them. All existing ingest helpers do not need to be wrapped into one giant transaction.
- Reconciliation of an ingest intent after a crash:
  - if matching completed `import_history` or `review_queue` data exists for the logical source after job creation, mark the job succeeded and record the reconciled outcome without moving the file again;
  - if the destination exists and the source is missing but no completed history/review exists, move the file back from destination to the original logical inbox source using the safe no-overwrite move (removing only a generated `.reason.json` if no review row references it), clear the intent and schedule the job for retry;
  - if both source and destination exist or neither exists, fail terminal with `reconcile_required` and leave files untouched for operator inspection.
- If the source path is missing and no move intent or history exists, fail terminal with `file_missing`.
- Crash after domain history commit but before job success is reconciled by the history check; recording/file/file count stays one and no second library move occurs.
- Existing duplicate checks (SHA256 and Chromaprint), review revision checks and safe no-overwrite moves remain additional guards.
- Repeated execution of a terminal job is rejected unless it is claimed again through the normal runtime. The runtime never creates a second job for an active snapshot.
- Review job stale/duplicate behavior remains as implemented, with retry scheduling only for transient infrastructure errors. Review file move intent is still reconciled before retry.

## Worker loop and heartbeat

The worker main loop remains under the existing `catalog-worker.lock` and keeps polling `inbox`.

Heartbeat freshness during long work is maintained by a small daemon heartbeat thread owned by the worker process. It uses its own SQLite connection with WAL and busy timeout, writes `heartbeat_at` every `MUSIC_WORKER_HEARTBEAT_SECONDS` (default 10) in a short transaction, and extends `lease_until` for the currently claimed job by the lease duration so a live worker is not treated as expired during a long decode, fingerprint or network call. It only updates heartbeat/lease fields and never touches domain tables. The thread is stopped and joined on shutdown, and direct runtime calls in tests can use the same refresh function without starting a thread. SQLite busy on a heartbeat write is logged safely and retried on the next tick.

Worker lifecycle:

- Install SIGTERM/SIGINT handlers in the worker entrypoint that set a stop flag, let the current bounded step finish, stop the heartbeat thread and mark `worker_heartbeats.status='stopped'`.
- Start registers/upserts `worker_heartbeats` with `status='idle'` and starts the heartbeat thread.
- Startup under the lock recovers all running jobs and move intents left by the previous process before claiming new work.
- Periodic loop recovers only expired leases.

Each loop iteration:

1. Refresh heartbeat and promote due retry jobs.
2. Find stabilized inbox files, enqueue missing `ingest.process` jobs for their snapshots, skipping snapshots or logical paths with an existing job.
3. Claim and process available jobs (bounded batch per iteration so new inbox files are not starved). Supported types: `ingest.process`, `review.apply`.
4. Set current job id/type for the heartbeat thread while a job runs and clear it when idle.
5. Mark `last_success_job_id`, `last_success_job_type`, `last_success_at` when any job succeeds. On failure store only safe `last_error_code` and `last_error_summary`.
6. Clean empty inbox directories and sleep `POLL_SECONDS` while respecting the stop flag.

A job failure does not stop the loop. Unexpected ingest handler errors that are not classified as transient are quarantined using the existing `internal_error` path and fail the job terminal once, so the file is not looped forever.

## API health

`GET /api/v1/health` keeps existing `status`, `database`, `app_name`, `environment` fields and adds `worker`:

- `status`: `ready` (fresh heartbeat, idle), `busy` (fresh heartbeat, current job), `stale` (heartbeat older than threshold), `offline` (no heartbeat row, fresh row with `stopped` status, or table absent).
- `worker_id`, `heartbeat_at`, `current_job_id`, `current_job_type`.
- `last_success_job_id`, `last_success_job_type`, `last_success_at`.

Freshness threshold comes from `MLM_WORKER_STALE_SECONDS` (default 300). The health endpoint still returns HTTP `503` only when SQLite is unavailable; worker state is reported in `worker.status` so the web container healthcheck remains valid before the worker starts and shows stale/offline worker clearly. Worker queries tolerate a database without the heartbeat table and report `offline`.

No job payloads, paths, tokens or raw errors appear in health responses.

## Migration and compatibility

- `0005_worker_runtime` creates `worker_heartbeats`, cancels duplicate active legacy `ingest.process` jobs sharing `entity_id` (keeping the oldest), and creates the active ingest unique index; downgrade drops only the table and index and leaves job rows intact.
- Worker `SCHEMA` includes the new table/index and `SCHEMA_VERSION = 6`; existing worker databases migrate in place without changing domain data.
- Existing queued `review.apply` and `ingest.process` jobs remain claimable. Existing review tests and API behavior stay compatible.
- Existing migration tests that assert `head` version update to `0005_worker_runtime`; new migration tests cover fresh upgrade, upgrade from worker schema v5 with data, and downgrade to `0004_review_workflow`.

## Failure and test coverage

Tests must cover real behavior with temp SQLite and temp inbox/library/quarantine directories, mocking only external commands/network/time:

- retry scheduling persists `failed_retryable`, `attempt_count`, `job_attempts`, `job_events` and future `next_run_at`; due promotion respects time.
- `Retry-After` seconds and HTTP date parsing; 429/5xx and timeout leave the file in `inbox` with no catalog rows, then a later due attempt succeeds with one file/recording row.
- lease expiry interruption: expired running job attempt becomes `interrupted`, job retries if attempts remain, terminal after exhaustion; review move intent still reconciled exactly once.
- restart recovery: new worker startup immediately interrupts unexpired running jobs left by the previous lock holder, reconciles move intents, resumes persisted `failed_retryable` job and completes it; repeat processing after prior history does not duplicate files or rows.
- ingest move intent: crash after library or quarantine move but before domain writes moves the file back to inbox and retries safely; crash after history is reconciled as success without a second move or duplicate row.
- heartbeat thread or refresh function keeps heartbeat and active job lease fresh during a long handler; stopped worker maps to offline.
- main worker loop integration: stable inbox file enqueued once, claimed, processed and heartbeat last-success updated; same snapshot not enqueued twice; legacy active ingest job by payload path blocks duplicate enqueue.
- review job retry/terminal classification and existing review workflow regressions.
- API health: ready, busy, stale, offline, missing heartbeat table, last successful job fields, safe response without paths/payloads; database failure keeps 503.
- migration v5 fresh/existing/downgrade.

## Decisions left to the implementation plan

- Exact module/function names and signatures inside `worker/job_runtime.py`, as long as both worker paths share the runtime and tests can inject `now`.
- Exact jitter source and bound, with deterministic test injection.
- Whether review worker keeps thin wrapper functions or delegates directly to runtime helpers.
- Test fixture layout for fake time and worker loop iterations.
