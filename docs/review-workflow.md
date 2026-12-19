# Import review workflow

Issue #12 adds read and command endpoints for the import review queue plus atomic worker execution. The API never moves files or modifies domain tables directly.

## Schema

Alembic revision `0004_review_workflow` adds the job tables (worker schema v5); revision `0005_worker_runtime` adds worker heartbeats and the active ingest snapshot index and raises worker schema to v6:

- `jobs`: durable commands with type, status, payload/result JSON, review link, revision, idempotency key, attempts, worker lease and error fields;
- `job_attempts`, `job_events`: execution attempts and state transition history;
- `idempotency_keys`: method/path/key scoped request hashes and stored responses;
- `audit_events`: append-only action log with actor, action, entity, request/job IDs, outcome and safe JSON details.

## API endpoints

All endpoints are under `/api/v1`:

- `GET /reviews`: filters `status`, `reason`, `artist`, `date` (`YYYY-MM-DD`, matched to `created_at` date prefix); pagination `limit` (1..200, default 50) and `offset`; returns items with parsed `details`, `revision`, timestamps, logical volume paths and total.
- `GET /reviews/{review_id}`: full review card with `details`, `revision` and `ETag: "<revision>"`.
- `POST /reviews/{review_id}/approve`: body requires `artist`, `title`; optional `album`, `albumartist`, `track`, `disc`, `date`, `version_type`, `base_title`, `version_flags`.
- `POST /reviews/{review_id}/reject`: body requires non-empty `note`.
- `POST /reviews/{review_id}/requeue`: empty or `{}` body.

Every mutating request requires:

- `Idempotency-Key` header: missing returns `400 missing_idempotency_key`; replaying the same key, method, path and body returns the stored `202` response and job ID without creating a second job; same key with a different body returns `409 idempotency_conflict`.
- `If-Match` header with current review revision (quoted or plain integer): missing returns `428 if_match_required`, malformed returns `400 invalid_if_match`, stale returns `412 stale_revision` with current and provided revisions in `detail`.

The API validates review exists (`404 review_not_found`), review status (approve/reject/requeue allow `pending` or `failed`; other statuses return `409 review_state_conflict` with allowed statuses) and absence of an active `review.apply` job for the review (`409 review_job_active`). A partial unique index `uq_jobs_active_review_apply` on `jobs(review_id)` for queued/running `review.apply` jobs enforces this under concurrency; unique violations map to `409 review_job_active`. In one transaction it inserts the `review.apply` job, first `job_events` row, idempotency key and accepted `audit_events` row, then returns `202 {"job_id": "...", "status": "queued"}`. The review row and files remain unchanged by the API. Paths in responses are converted to logical `inbox/...`, `library/...` or `quarantine/...` paths; absolute host paths are never returned.

## Error format

Product errors use `application/problem+json` with `type`, `title`, `status`, `detail`, `instance`, `code` and `request_id`; validation errors include an `errors` list with field locations and messages. `detail` states what to correct, such as a stale revision, missing header or invalid field. SQLAlchemy `OperationalError` returns `503 database_unavailable`; unexpected exceptions return sanitized `500 internal_error` without exception text or host paths.

## Worker execution

`worker/job_runtime.py` provides the shared persisted job runtime used by both review and ingest jobs: atomic claims with lease and attempt tracking, retry policy and backoff, `Retry-After` handling, lease recovery, success/failure fencing and heartbeats. `worker/review_worker.py` provides `claim_review_job(db, worker_id, lease_seconds)` and `process_review_job(db, job_id, worker_id, inbox_dir, quarantine_dir)` on top of that runtime. Full status, retry, env and health details are in [job-runtime.md](job-runtime.md).

- Review jobs use the `review.apply` retry policy: maximum 3 attempts, base delay 5 seconds and maximum delay 300 seconds, overridable through `MUSIC_REVIEW_MAX_ATTEMPTS`. Retryable failures schedule `failed_retryable` with `next_run_at`, persist attempt/event/audit rows and clear the lease; due retries are promoted to `queued` by the main loop.
- Claiming uses SQLite `BEGIN IMMEDIATE`, atomically moves the oldest due queued `review.apply` job to `running` with worker ID, lease, incremented attempt count, `job_attempts` row and `claimed` event. Concurrent workers receive at most one claim for a job, and ownership is fenced by `status='running'` plus `worker_id`.
- Processing validates payload JSON, action, positive integer `expected_revision`, metadata and note before applying; malformed/missing payload fields fail terminally as `invalid_job_payload` instead of leaving a running job. Stale revision, state conflict, missing review or terminal conflicts are not retried.
- Processing re-reads the review and verifies `expected_revision` and allowed status (`pending` or `failed`). Stale revision, state conflict, missing review/file or invalid payload moves the job to `failed_terminal` with safe error code/summary and failed audit/attempt/event without moving files; failed review applications move a claimed review from `queued` (or `pending` file-missing) to `failed` with incremented revision and `review_failed` history.
- `approve` and `requeue` use two short phases: phase one validates, chooses the inbox destination under the write lock, sets review `queued` with incremented revision, stores the move intent in job result/event and commits; the file move runs outside the SQLite lock; phase two saves/removes `manual_overrides`, inserts `review_approved`/`review_requeued_auto` history, creates a queued `ingest.process` job, marks the job succeeded and writes succeeded audit. Transient failures in phase one, file move or phase two are recorded as retryable (`apply_failed`, `move_failed` or `reconcile_required`) with backoff and attempt accounting. If phase two is interrupted, `reconcile_review_jobs(db, ...)` inspects running or scheduled jobs with `move_intent`, finishes the move if needed and completes the database finalization or marks the review `failed` when attempts are exhausted.
- Safe move never overwrites an existing inbox file: same-filesystem installs use an atomic no-replace hard link then source unlink; cross-filesystem copies go to a hidden exclusive temp file with fsync, link to destination without replacement, remove temp and unlink source. If source unlink fails after copy, the newly installed destination is removed before raising. Duplicate destination names are chosen under the write lock with a review/job suffix and active running move intents reserve their destination names; a second move for the same basename creates a distinct file while both files remain intact. Missing review SHA256 is computed from the source before moving so overrides and history keep the digest.
- `reject` marks review `rejected` with `resolved_at` and note, inserts `review_rejected` history without moving/deleting the file, and succeeds.
- Worker error summaries, history paths and audit details use logical paths and do not include absolute host paths or raw exception messages.
- `run_review_jobs(db, ...)` loops claim/process for queued jobs. The main worker loop reconciles due review jobs periodically and all pending review move intents at startup under `MUSIC_WORKER_ID`.

## Tests

- `tests/backend/test_migration_v4.py`: fresh/worker upgrade and downgrade of operational tables.
- `tests/backend/test_review_api.py`: list/detail/filter/date/pagination/ETag, logical path redaction, approve/reject/requeue jobs, idempotent replay/conflict, missing headers, stale revision, validation and state/job conflicts, problem+json database/internal errors, unique active-job index, audit and idempotency rows, unchanged review.
- `worker/test_review_worker.py`: approve/reject/requeue transitions, file moves, override/history/audit/ingest jobs, concurrent claim, duplicate/stale job failure without double move, same-basename no-overwrite moves, failed review transition without absolute paths, malformed payload failure, retry attempt accounting, due reconciliation and crash reconciliation.
- `worker/test_job_runtime.py` and `worker/test_worker_loop.py`: shared retry/lease/fencing runtime and main loop dispatch.
