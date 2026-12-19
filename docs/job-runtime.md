# Worker Job Runtime

Issue #14 adds a single persisted job runtime for `review.apply` commands created by the API and `ingest.process` work created from stable files in `inbox`. Long-running work survives crashes, restarts and temporary upstream failures without losing files or duplicating catalog rows.

## Schema

Alembic revision `0005_worker_runtime` revises `0004_review_workflow` and worker schema version becomes `6`:

- `worker_heartbeats`: one row per `worker_id` with `started_at`, `heartbeat_at`, `status` (`idle`, `running` or `stopped`), `current_job_id`, `current_job_type`, `last_success_job_id`, `last_success_job_type`, `last_success_at`, `last_error_code`, `last_error_summary` and `updated_at`.
- Unique partial index `uq_jobs_active_ingest_snapshot` on `jobs(entity_id)` where `type='ingest.process'` and `status IN ('queued', 'running', 'failed_retryable')`.
- Unique partial index `uq_jobs_active_review_apply` on `jobs(review_id)` where `type='review.apply'` and `status IN ('queued', 'running', 'failed_retryable')`, replacing the legacy `0004_review_workflow` definition that excluded `failed_retryable`.
- Migration cancels duplicate active `ingest.process` rows sharing an `entity_id` and duplicate active `review.apply` rows sharing a `review_id`, keeping the oldest and recording `error_code='migration_duplicate'` with a safe summary and `cancelled` event. The worker catalog upgrade performs the same cleanup before creating its active job indexes.
- Downgrade drops `worker_heartbeats` and the active ingest snapshot index, restores the `0004_review_workflow` active review index definition and leaves job rows intact.

Only safe identifiers, timestamps, error codes and short redacted summaries are stored or exposed. Payloads, paths, tokens and raw exception text are not written to health or audit details.

## Job identity

- `ingest.process` jobs use `entity_type='inbox_file'` and `entity_id='inbox/<relative_path>|<size>|<mtime_ns>'` for watcher-created snapshots. The payload contains only the logical `inbox_path`, `size`, `mtime_ns` and optional `review_id` or `source`.
- Legacy active `ingest.process` rows without snapshot fields remain processable by resolving the logical path only; enqueue checks avoid a second active job for the same logical path.
- `review.apply` jobs use the existing review job payload (`action`, `review_id`, `expected_revision`, metadata or note) and the existing active review index.
- A terminal ingest job for a snapshot prevents automatic re-enqueue of the same unchanged file. A changed file gets a new snapshot identity.

## Lifecycle and statuses

Job statuses are `queued`, `running`, `succeeded`, `failed_retryable`, `failed_terminal` and `cancelled`.

1. Creation inserts a `queued` job with `max_attempts` from the job type policy and a `created` event.
2. `claim_next_job` atomically selects the oldest due `queued` job under SQLite `BEGIN IMMEDIATE`, sets `running`, `worker_id`, `lease_until`, increments `attempt_count`, sets `started_at` on the first claim, inserts a `job_attempts` row and records a `claimed` event.
3. Success records domain changes where applicable, job status `succeeded`, attempt status `succeeded`, a `completed` event, an audit row and the worker heartbeat last-success fields.
4. A retryable failure with attempts remaining marks the attempt and job `failed_retryable`, stores a safe `error_code` and `error_summary`, schedules `next_run_at`, clears the lease and records `retry_scheduled`.
5. `promote_due_jobs` returns `failed_retryable` jobs with `next_run_at <= now` to `queued` and records `retry_ready`.
6. A terminal failure marks the attempt and job `failed_terminal`, sets `finished_at`, clears the lease, records `failed` and writes a failed audit event. Exhausted attempts become `failed_terminal`.
7. `finish_job_success` and `fail_job` fence on `status='running'` and matching `worker_id`; calls for jobs owned by another worker or already settled are rejected without mutation.

## Retry policy

| Job type | Max attempts | Base delay | Max delay |
| --- | --- | --- | --- |
| `ingest.process` | 5 | 30 seconds | 3600 seconds |
| `review.apply` | 3 | 5 seconds | 300 seconds |

Without a valid `Retry-After`, delay is `min(max_delay, base * 2^(attempt_count - 1))` plus up to 20 percent jitter, where `attempt_count` is the current attempt number. A valid positive server `Retry-After` header or value (delta seconds or an HTTP date relative to current UTC time) replaces the calculated delay exactly, is capped at 86400 seconds and may exceed the job type maximum delay. Invalid, zero or past values fall back to exponential backoff.

Permanent errors such as `stale_revision`, `invalid_job_payload`, `review_not_found`, `file_missing`, `source_changed`, `review_state_conflict` and `job_not_claimed` go directly to `failed_terminal`. Transient errors such as `upstream_unavailable`, `timeout`, `lease_expired`, `move_failed`, `apply_failed`, `reconcile_required` and SQLite busy use retry scheduling.

Configuration environment variables:

| Variable | Default | Purpose |
| --- | --- | --- |
| `MUSIC_JOB_LEASE_SECONDS` | `900` | Lease duration for claimed jobs |
| `MUSIC_WORKER_ID` | `worker-1` | Worker identity stored in heartbeats and leases |
| `MUSIC_WORKER_HEARTBEAT_SECONDS` | `10` | Heartbeat thread refresh interval |
| `MUSIC_INGEST_MAX_ATTEMPTS` | `5` | Maximum attempts for `ingest.process` |
| `MUSIC_REVIEW_MAX_ATTEMPTS` | `3` | Maximum attempts for `review.apply` |

Invalid or non-positive environment values fall back to defaults.

## Ingest response and MusicBrainz failures

`process_ingest_job` verifies the snapshot size and mtime before processing. A changed file fails terminal with `source_changed` so the new snapshot can be handled separately. Expected handling outcomes such as imported, imported manual, duplicate exact, duplicate acoustic, metadata review, version collision, missing metadata, decode failure and read failure finalize the job as `succeeded` with a safe result containing the outcome code and optional review, recording, file or library identifiers. Quarantining a file is a successful handling outcome.

MusicBrainz lookup keeps one request per second spacing and makes no hidden retry loops:

- `429`, `500`, `502`, `503` and `504` raise `MusicBrainzUnavailable` with an optional parsed `Retry-After`.
- Network errors and timeouts raise `MusicBrainzUnavailable` as retryable.
- `400` keeps the empty-result behavior.

`process_file` maps `MusicBrainzUnavailable` to retryable `upstream_unavailable`. The file stays untouched in `inbox`, no catalog, review or history rows are written and the job persists `failed_retryable` with `next_run_at`. The retry state survives worker restart; once MusicBrainz recovers, the next attempt processes the same file once. If attempts are exhausted the job becomes `failed_terminal`, the file remains in `inbox` and the watcher does not automatically enqueue the same snapshot again. Unexpected handler errors are quarantined through the existing `internal_error` path and fail the job terminal once.

## Move intent and reconciliation

Every physical ingest move to `library` or `quarantine` is preceded by a durable intent committed in `jobs.result_json` and a `move_intent` event. The intent records `step='moving'`, logical source and destination paths, move kind (`library` or `quarantine`) and outcome metadata. Existing history, review, catalog and job writes continue in short transactions after the move.

Reconciliation after a crash or lease expiry inspects the actual files and existing completion records:

- If matching completed `import_history` or `review_queue` rows exist for the logical source after job creation, the job is marked succeeded with the reconciled outcome and no second move occurs.
- If the destination exists, the source is missing and no completion exists, the file is moved back to the logical inbox source using the safe no-overwrite move, a generated orphan `.reason.json` is removed when no review row references it, empty parent directories are cleaned and the job is requeued for retry.
- When the move had not started (source exists, destination missing), the job is requeued and its snapshot identity refreshed.
- If both or neither path exists, or the intent or payload is invalid, the job fails terminal with `reconcile_required` or `internal_error` and files are left untouched for operator inspection.
- A missing source without a move intent or completion fails terminal with `file_missing`.

Review move intents are reconciled by `reconcile_review_jobs`: a pending move is completed if needed, then database finalization succeeds or retry scheduling applies. Terminal conflicts such as stale revision or missing file fail the review and are not retried.

Repeated or reconciled jobs do not duplicate files or catalog rows. Existing duplicate checks, revision checks and no-overwrite moves remain additional guards.

## Startup recovery and main loop

The worker main loop runs under the existing `catalog-worker.lock`. Startup, after acquiring the lock, immediately treats all `running` jobs left by a previous process as interrupted regardless of `lease_until`: open attempts are closed as `interrupted` with `lease_expired`, jobs retry when attempts remain or become terminal when exhausted, and all ingest and review move intents are reconciled before new work is claimed. Periodic loop recovery handles only expired leases (`lease_until <= now`) so a live worker is not interrupted.

The main loop iterates bounded batches:

1. Refresh heartbeat, reconcile due review and ingest intents, promote due retry jobs and recover expired leases.
2. Find stabilized inbox files, enqueue missing `ingest.process` snapshot jobs and skip snapshots or logical paths with an active job.
3. Claim jobs whose `next_run_at` is due and dispatch `ingest.process` and `review.apply`. Unsupported job types fail terminal with `unsupported_job_type`.
4. Track current job identity for the heartbeat thread and update heartbeat status to `running`/`idle`.
5. Record `last_success_job_*` on success and only safe `last_error_code`/`last_error_summary` on failure.
6. Clean empty inbox directories and sleep the poll interval while respecting the stop flag.

The worker registers a heartbeat at startup with status `idle`, installs SIGTERM/SIGINT handlers, and on shutdown stops and joins the heartbeat thread and marks the row `stopped`. `HeartbeatThread` uses its own SQLite connection with WAL and busy timeout, refreshes `heartbeat_at` every `MUSIC_WORKER_HEARTBEAT_SECONDS` and extends `lease_until` for the currently claimed job by `MUSIC_JOB_LEASE_SECONDS`. It updates only heartbeat, lease and attempt lease fields and never touches domain tables.

## API health contract

`GET /api/v1/health` keeps `status`, `database`, `app_name` and `environment` and adds a `worker` object:

```json
{
  "status": "ok",
  "database": "ok",
  "app_name": "Music Library Manager",
  "environment": "production",
  "worker": {
    "status": "ready",
    "worker_id": "worker-1",
    "heartbeat_at": "2026-12-19T00:00:00+00:00",
    "current_job_id": null,
    "current_job_type": null,
    "last_success_job_id": "job_...",
    "last_success_job_type": "ingest.process",
    "last_success_at": "2026-12-19T00:00:00+00:00"
  }
}
```

Worker `status` values:

- `ready`: fresh heartbeat with no current job and a row status other than `stopped`.
- `busy`: fresh heartbeat with a current job.
- `stale`: heartbeat older than `MLM_WORKER_STALE_SECONDS` (default 300).
- `offline`: no heartbeat row, missing heartbeat table, unreadable timestamp, a fresh row with status `stopped`, or database unavailable.

The endpoint still returns HTTP `503` only when SQLite is unavailable, with the same typed error payload and `worker.status='offline'`. Worker state is reported in `worker.status` so the web healthcheck stays valid before the worker starts. No paths, payloads, tokens or raw errors appear in health responses, and unsafe worker fields are omitted rather than returned.

## Verification

- `worker/test_job_runtime.py`: retry scheduling, `Retry-After` parsing and HTTP-date handling, backoff/jitter bounds, lease expiry interruption and exhausted attempts, move intent, fencing and heartbeat helpers.
- `worker/test_musicbrainz_retry.py`: MusicBrainz 429/5xx/timeout classification and retry metadata without hidden loops.
- `worker/test_worker_loop.py`: startup recovery, main loop dispatch, heartbeat thread freshness and stopped state, snapshot idempotency and move reconciliation.
- `worker/test_review_worker.py`: shared review retry, lease/fencing and reconciliation regression coverage.
- `tests/backend/test_worker_health.py`: ready, busy, stale, offline, stopped, missing table and safe last-success response fields.
- `tests/backend/test_migration_v5.py`: fresh Alembic upgrade, upgrade from `0004_review_workflow` with duplicate active ingest and review rows, downgrade to `0004_review_workflow` with the legacy review index definition, fresh worker catalog schema v6, and opening an existing worker schema v5 database with duplicate active ingest and review rows.
