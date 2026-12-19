# API, Background Jobs and Data Ownership

This document defines the target boundaries between web/API, worker, catalog, file volumes, the Yandex Music adapter and external sources. It complements [architecture.md](architecture.md), [domain-model.md](domain-model.md) and [ADR 0002](decisions/0002-api-boundaries-and-data-flow.md). Implementation of the API, worker, schema and Docker services is tracked by separate tasks.

## 1. Component Boundaries

### Web UI

- Runs only in the browser and calls web/API over HTTP `/api/v1`.
- Has no direct access to SQLite, file volumes, secrets or external APIs.
- Displays state, sends user commands and shows `job_id`, errors and history.
- Does not store the Yandex Music token and does not receive it from the API.

### Web/API

- The only entry point for the browser and external administrative HTTP clients.
- Serves catalog read models: overview, artists, recordings, releases, files, quality, history and service status.
- Accepts user commands: review decisions, synchronization runs, job retries and library reindexing.
- Validates input, checks optimistic concurrency, writes the command intent and an audit record to SQLite in one short transaction.
- Creates a `jobs` row and returns `202 Accepted` when an operation requires worker. Long operations do not run inside an HTTP request.
- Reads catalog domain tables but does not modify them directly and does not move files.
- Does not call Yandex Music, MusicBrainz or other external sources.
- Does not read the Yandex Music secret. Secrets and cookies never appear in responses, logs or audit.

### Worker

- The sole writer of the domain catalog, the `inbox`, `library`, `quarantine` volumes and background job results.
- Claims jobs from SQLite, processes files, applies review decisions, runs synchronization and performs permitted source downloads.
- Calls external source adapters only from the worker process.
- Moves files atomically within a filesystem and records quarantine reasons, import history and execution audit.
- Guarantees idempotent job execution after a crash or redelivery.
- Never exposes secrets and never bypasses authorization, access limits or DRM.

### SQLite Catalog and Operational State

- One SQLite file in WAL mode on the `database` volume: catalog and operational tables (`jobs`, `idempotency_keys`, `audit_events` and others).
- Catalog domain tables are owned by the worker for writing; web/API reads them for queries.
- Web/API creates `idempotency_keys` and incoming `jobs` rows; worker manages job attempts and lifecycle states.
- `audit_events` is append-only: web/API records user commands, worker records results and system events.
- Schema changes happen only through Alembic with a migration and verification against the existing database. A backup is taken before migration, and writers are stopped during migration.
- Transactions are short. External HTTP calls and large file moves do not run inside a transaction.

### File Volumes

- `inbox`: ingress zone. Users, import scripts and permitted downloads place only fully written files there. Temporary names start with a dot or use `.part`, `.tmp`, `.crdownload`, `.download`. Worker is the only consumer that moves ready files to `library` or `quarantine`.
- `library`: the only active library. Writer is worker only. The existing `music-catalog` and new services must not modify these files simultaneously; ownership of the volume is fixed separately during the staged transition. Navidrome and Music Assistant read the volume only.
- `quarantine`: files under review or with errors, with `<file>.reason.json` stored beside them. Writer is worker only. An approve/requeue decision returns the file to `inbox` through a job; reject does not delete the file.
- `database`: SQLite database and WAL/SHM service files. Access is limited to web/API, worker and the migration process. Backups and logs are stored outside git.

### Yandex Music Adapter

- A minimal in-house client for the required authorized operations, with no dependency on a third-party downloader.
- Runs only inside worker as an adapter library; it is not a separate service or new stack.
- Uses user authorization and permitted APIs, respecting limits and `Retry-After`.
- Reads the token only from an external secret file or worker environment variables. The token never enters SQLite, `audit_events`, logs, HTTP responses or issues.
- If token refresh is required, the adapter atomically persists it only to a dedicated runtime secret file outside git, owned by the worker user.
- Fetches favorites and metadata and returns normalized data to worker. A permitted track download goes into a temporary worker staging file; after validation the file atomically enters `inbox` and goes through the shared import pipeline.
- When download is unavailable because of licensing, authorization or API limits, the adapter records it as a product limitation. Bypassing restrictions is forbidden.
- Track removal from favorites is recorded as an intent change and does not delete the local file.

### External Sources

- MusicBrainz, Yandex Music and future permitted sources are reachable only by worker through adapters.
- Web/API and web UI make no outbound requests to external sources.
- External API responses are cached or reused within a job when the source rules allow it.
- Source failures never delete local files, records or history. An unavailable permitted source is reported as a limitation, not as grounds to bypass access.

## 2. General API Rules

- Base path: `/api/v1`.
- Exchange format: JSON UTF-8, except for serving frontend static files.
- Resource identifiers: stable numeric catalog `id` values or string UUIDs for jobs and sync runs.
- Time: ISO 8601 UTC.
- File paths in responses: logical or relative paths inside the configured volume (`inbox/...`, `library/...`, `quarantine/...`). Absolute host paths are not exposed in public API responses or audit.
- Lists: `limit` (default 50, max 200) and `offset` (default 0); filters and sorting are limited to an explicit whitelist. Cursor pagination may be added later for large collections without changing existing fields.
- Mutable aggregates (`review_queue`, `quality_upgrades`, `files`) have `revision` and `ETag`. Commands with `If-Match` protect against decisions based on stale state. Settings are read-only through this API.
- All mutating requests (`POST`, `PUT`, `PATCH`) require an `Idempotency-Key` header. Missing header returns `400`.
- Accepted background command response: `202 Accepted` with `{ "job_id": "...", "status": "queued" }`. Repeating with the same `Idempotency-Key` and body returns the original response.
- API errors use `application/problem+json` as defined by RFC 9457 for product endpoints. The initial backend health skeleton returns a typed `HealthErrorResponse` JSON payload on `503`; this is a documented transitional subset until the shared error handler replaces it.

### Access and Trust Boundary

- Web/API is a local operator service. Bind it to loopback or an internal Docker network behind the existing authenticated reverse proxy; direct exposure to an untrusted LAN or the public internet is forbidden by default.
- When authentication is enabled, callers use either a scoped operator bearer token or an identity asserted by the trusted reverse proxy after successful authentication. Untrusted clients must not be able to set identity headers directly.
- Requester identity for `Idempotency-Key` scoping and audit `actor_id` comes from that authenticated subject. Missing or invalid credentials return `401`; an authenticated subject without permission returns `403`. In explicit no-auth loopback mode the fixed identity is `local_operator`; it must never be accepted from a non-loopback connection.
- A local single-operator loopback deployment may omit proxy authentication. If no authentication is configured, binding to a non-loopback interface is a configuration error.
- Browser mutating requests require an explicit same-origin `Origin` check plus either a CSRF token or SameSite cookie protection; missing or cross-origin requests are rejected. `Idempotency-Key` does not replace authentication, origin validation or CSRF checks.
- Secrets and bearer tokens must never appear in URLs, logs, audit records or responses.

## 3. Planned Endpoints

### Service and Overview

| Method | Path | Purpose | Changes state |
| --- | --- | --- | --- |
| `GET` | `/api/v1/health` | Process check, SQLite accessibility and worker readiness by heartbeat | No |
| `GET` | `/api/v1/meta` | API version, API prefix, app name, environment and non-secret runtime flags; schema/capabilities may be added later | No |
| `GET` | `/api/v1/dashboard/summary` | Library counts, review queue, Lossy candidates and last sync state | No |
| `GET` | `/api/v1/dashboard/quality` | Distribution by format, quality and upgrade candidates for charts | No |
| `GET` | `/api/v1/dashboard/activity` | Recent import, decision and sync events without secrets | No |

### Library

| Method | Path | Purpose | Changes state |
| --- | --- | --- | --- |
| `GET` | `/api/v1/artists` | Artist list with search and pagination | No |
| `GET` | `/api/v1/artists/{artist_id}` | Artist card, relationships and recordings | No |
| `GET` | `/api/v1/recordings` | Recording version list filtered by version, quality and upgrade availability | No |
| `GET` | `/api/v1/recordings/{recording_id}` | Recording card: version, artists, releases, files, sources, candidates and history | No |
| `GET` | `/api/v1/releases` | Release list | No |
| `GET` | `/api/v1/releases/{release_id}` | Release card and track list | No |
| `GET` | `/api/v1/files/{file_id}` | File passport, quality, state, revision/ETag, SHA256, Chromaprint and related sources | No |
| `POST` | `/api/v1/files/{file_id}/purge` | Explicitly delete a retained `replaced` copy or discard a staged `pending_replacement` candidate after confirmation | Job, audit |
| `POST` | `/api/v1/library/reconcile` | Enqueue `library.reconcile` to compare existing `library` with the catalog | Creates job and audit |

`library.reconcile` indexes new files and fixes unambiguous path mismatches. It does not delete unique versions, overwrite active files or start writing to `library` without verifying that the previous writer is stopped.

`purge` requires body `{"confirm": true}`, an `Idempotency-Key` and current file `If-Match`; unknown `file_id` returns `404`. It is allowed when file state is `replaced` (delete retained old copy) or `pending_replacement` (discard staged candidate); it returns `409` for `active`, `missing` or already `purged` files. The `file.purge` job deletes only the retained or staged physical copy, marks the file `purged`, keeps metadata/history/audit, and for a `pending_replacement` candidate clears `quality_upgrade.candidate_file_id` and returns the upgrade to `pending`. Files removed from playlists or favorites are not eligible through this endpoint.

### Review Queue

| Method | Path | Purpose | Changes state |
| --- | --- | --- | --- |
| `GET` | `/api/v1/reviews` | Queue filtered by status, reason, artist and date | No |
| `GET` | `/api/v1/reviews/{review_id}` | Review details, quarantine file, reason, metadata and history | No |
| `POST` | `/api/v1/reviews/{review_id}/approve` | Confirm metadata and enqueue `review.apply` with action `approve` | Job, audit |
| `POST` | `/api/v1/reviews/{review_id}/reject` | Reject without deleting the file, enqueue `review.apply` with action `reject` | Job, audit |
| `POST` | `/api/v1/reviews/{review_id}/requeue` | Return to automatic processing, enqueue `review.apply` with action `requeue` | Job, audit |

`approve` body: required `artist`, `title`; optional `album`, `albumartist`, `track`, `disc`, `date`, `version_type`, `base_title`, `version_flags`. Web/API validates fields and stores command intent in a job; worker applies the catalog change, moves the file from `quarantine` to `inbox` and enqueues `ingest.process` only after a successful step. `reject` requires a non-empty `note`. All three commands require the current `revision` via `If-Match`; stale state returns `412`. Web/API never writes `review_queue` directly. The review remains `pending` while no worker has claimed the job. Worker sets `queued` when it claims the valid `review.apply` command; if validation fails before that transition, the review stays `pending` and the job records `failed_terminal`; if failure happens after worker sets `queued`, worker moves the review to `failed` with the reason.

### Quality

| Method | Path | Purpose | Changes state |
| --- | --- | --- | --- |
| `GET` | `/api/v1/quality-upgrades` | Lossy upgrade candidates filtered by status and source availability | No |
| `GET` | `/api/v1/quality-upgrades/{upgrade_id}` | Current file passport, desired rank, known sources and history | No |
| `POST` | `/api/v1/quality-upgrades/scan` | Enqueue `quality.scan` to recompute candidates | Creates job and audit |
| `POST` | `/api/v1/quality-upgrades/{upgrade_id}/fetch` | Enqueue `source.fetch` for the best permitted source of this candidate | Job, audit |
| `POST` | `/api/v1/quality-upgrades/{upgrade_id}/replace` | Explicitly apply a validated better file as the active replacement | Job, audit |

Automatic Lossy to Lossless transcoding is forbidden. `quality.scan` only computes candidates and links to permitted sources. `fetch` requires a known permitted source and returns `409` if a matching active file or active fetch already exists, if the candidate is terminal, or with `409 candidate_already_staged` when the upgrade already has a staged candidate file in `pending_replacement` state (upgrade status `candidate_ready`). Repeating the same request with the same `Idempotency-Key` and body returns the original response instead of creating a second job. A staged candidate is never silently superseded: to try another source, operator must explicitly purge the staged candidate through `POST /api/v1/files/{file_id}/purge` first. At most one active `pending_replacement` candidate may exist per quality upgrade, recording and version.

Candidate staging lifecycle: when `source.fetch` places a better file into `inbox`, `ingest.process` validates it through the normal pipeline. If it matches the same recording and version as the active file, `ingest.process` never activates it automatically. Worker records a `files` row in state `pending_replacement`, moves the validated file to `quarantine/pending-replacement/...`, and links it to the quality candidate as `candidate_file_id` (candidate status `candidate_ready`). If another distinct `pending_replacement` candidate already exists for that upgrade/recording/version, worker does not overwrite `candidate_file_id`; the incoming file is quarantined with reason `replacement_candidate_exists` for explicit review, while an exact SHA256 duplicate is not imported twice. A file of a different version or a non-better quality follows normal duplicate/review rules. `GET /api/v1/quality-upgrades/{upgrade_id}` exposes `candidate_file_id` once ready.

`replace` requires current `revision` via `If-Match` and a body with `new_file_id`; optional `delete_old_copy` defaults to `false`. `new_file_id` must equal the upgrade candidate's `candidate_file_id` with `pending_replacement` status of the same recording and version; otherwise API returns `409 candidate_not_ready` or `422`. If `delete_old_copy` is `true`, the request body must also include `confirm_delete_old_copy: true` and `expected_revision` equal to the current upgrade revision (matching `If-Match`), otherwise API returns `422`. The replacement job `quality.apply` moves the candidate into `library` as the new `active` file, marks the old active file `replaced` with `replaced_by_file_id`, preserves recording/version history and audit, and updates the upgrade to `applied`. With `delete_old_copy=false`, the old physical copy is moved to `quarantine/replaced/...`, remains state `replaced`, and is available for a later explicit purge. With `delete_old_copy=true` and confirmation, worker verifies the new active file first, deletes the old physical copy, and transitions the old file directly to state `purged` while preserving `replaced_by_file_id`, metadata, history and audit. Replacing an active file never happens automatically.

### Yandex Music

| Method | Path | Purpose | Changes state |
| --- | --- | --- | --- |
| `GET` | `/api/v1/yandex/status` | Adapter configuration, last sync time and status without token | No |
| `POST` | `/api/v1/yandex/sync` | Enqueue `yandex.sync` | Job, audit |
| `GET` | `/api/v1/yandex/sync-runs` | Synchronization run history | No |
| `GET` | `/api/v1/yandex/sync-runs/{run_id}` | Run details, counters and errors | No |
| `GET` | `/api/v1/yandex/sync-items` | Sync items filtered by run and status | No |
| `POST` | `/api/v1/yandex/sync-items/{item_id}/fetch` | Enqueue `source.fetch` for a missing track if the source is permitted | Job, audit |

Repeating `POST /api/v1/yandex/sync` while a sync is already running with the same `Idempotency-Key` returns the existing job. A missing `Idempotency-Key` always returns `400`. A request with a different valid `Idempotency-Key` while a job is active returns `409 sync_already_running`. `fetch` is refused if the track is already in the local catalog, the source is not permitted or the same item is already being processed; local files are not modified.

### Jobs, History and Settings

| Method | Path | Purpose | Changes state |
| --- | --- | --- | --- |
| `GET` | `/api/v1/jobs` | Job list filtered by status, type and related entity | No |
| `GET` | `/api/v1/jobs/{job_id}` | Status, attempts, `next_run_at`, safe error summary and results | No |
| `POST` | `/api/v1/jobs/{job_id}/retry` | Create a new job for a manual retry of a permitted failed operation | New job, audit |
| `GET` | `/api/v1/history` | User-facing import, decision and sync history | No |
| `GET` | `/api/v1/audit` | Safe action log filtered by entity and date | No |
| `GET` | `/api/v1/settings` | Non-secret deployment parameters and limits | No |

Manual retry creates a linked `retry_of_job_id` record instead of overwriting the original job history. Settings are read-only through this API: the endpoint reports non-secret deployment parameters and limits; no settings mutation endpoint is planned in this contract. Secrets, tokens and their configuration are neither read nor modified through the API: they exist only in the external secret file or environment.

## 4. Background Jobs

### Job Types

| Type | Trigger | Owner | Main actions | Idempotency key |
| --- | --- | --- | --- | --- |
| `ingest.process` | `inbox` watcher, completion of `review.apply` or `source.fetch` | Worker | Stabilization, FFprobe, full decode, SHA256, Chromaprint, version classification, duplicate checks, MusicBrainz, import, quarantine or staging a validated better same-version file as `pending_replacement` | `sha256` after hashing; before hashing `volume:relative_path:size:mtime` as watcher key |
| `review.apply` | `approve`, `reject`, `requeue` from web/API | Worker | Verify status and `revision`, apply decision, move file when required, write history and audit | `review:{id}:{revision}:{action}` |
| `library.reconcile` | Manual run or maintenance schedule | Worker | Compare `library` with `files`, index missing records, report mismatches, fix unambiguous paths | `library.reconcile:{scope}:{request_id}` plus SHA256 check |
| `quality.scan` | Import completion or manual run | Worker | Recompute quality, create and update upgrade candidates without replacing files | `quality.scan:{request_id}` |
| `quality.apply` | Explicit replace command from web/API | Worker | Validate single `pending_replacement` candidate for same recording/version, move it into `library`, mark old file `replaced`, transition old file to `purged` only with explicit delete confirmation, preserve history and update upgrade status | `quality.apply:{upgrade_id}:{revision}:{new_file_id}` |
| `file.purge` | Explicit purge command from web/API | Worker | Delete retained `replaced` copy or discard `pending_replacement` candidate only with confirmation; mark file `purged`, preserve metadata/audit and clear pending candidate link | `file.purge:{file_id}:{sha256}` |
| `yandex.sync` | Manual run or schedule | Worker and adapter | Fetch favorites, match with catalog, create `sync_run` and `sync_item`, record favorite removals | `yandex.sync:{connection_id}:{request_id}`, active job is not duplicated |
| `source.fetch` | User request for a `sync_item` or quality candidate | Worker and source adapter | Download a permitted version into temporary staging, validate, atomically place in `inbox`, enqueue `ingest.process` | `source.fetch:{subject_id}:{source_id}:{expected_version}` |

`connection_id` is a non-secret configured connection identifier mapped to the worker's external Yandex Music token file. A single-account deployment uses a fixed `default` connection ID; adding another account requires a separate configured connection and secret. The token itself is never stored in catalog tables or job payloads.

### Job States

```text
queued -> running -> succeeded
                  -> failed_retryable -> queued (after next_run_at)
                  -> failed_terminal
queued -> cancelled
```

- Worker claims a job through an atomic conditional update with a lease (`lease_until`, `worker_id`). An expired lease returns the job to `queued` if the attempt did not complete.
- `attempt_count` increments when work starts; `max_attempts` is configured per job type.
- `failed_retryable` stores a safe `error_code`, a short summary and `next_run_at`.
- `failed_terminal` means attempts exhausted, a permanent error or a source restriction. Manual retry creates a new job with a new key and a `retry_of_job_id` link.
- Errors contain no tokens, cookies, authorization headers, full signed URLs or absolute host paths.
- Conflicting jobs cannot run in parallel for the same `review_id`, `sync_item_id`, `quality_upgrade_id`, pending replacement candidate, active file, recording or version. Replacement `source.fetch`, `quality.scan`, `quality.apply`, `ingest.process` staging and `file.purge` touching the same upgrade/recording/version share this conflict scope. Worker relies on atomic checks and SQLite unique constraints, not only in-memory locks.
- On success or terminal failure the job writes an `audit_events` record and updates user-facing history.

## 5. Idempotency, Consistency and Recovery

### HTTP

- `Idempotency-Key` is unique per method, path and requester identity. The `idempotency_keys` table stores normalized body hash, response reference and expiry.
- Repeating with the same key and body returns the stored response and creates no second job.
- Repeating with the same key and a different body returns `409 idempotency_conflict`.
- Commands also check domain state: `revision`/`If-Match`, permitted review or sync item status and absence of an active duplicate job.
- The command and audit record are created in one SQLite transaction. If job creation fails, no partially written decision remains.

### Worker and Filesystem

- Retrying a job after failure checks completed state through `sha256`, review/sync item identifiers and volume paths.
- Moves within a volume use a temporary name and atomic rename; a partially written file never becomes visible in `inbox` or `library`.
- Catalog, `import_history` and job transition writes use short transactions. A file move and SQLite write are not one atomic operation, so worker records step intent in the job/audit and reconciles the actual file location on startup after a crash.
- An exact SHA256 duplicate never creates a second physical copy. An exact acoustic duplicate of the same version never creates a new file record.
- Re-running `review.apply` after a file move never moves it a second time or duplicates history.
- Re-running `source.fetch` reuses staging or cleans it before a new attempt; a re-downloaded file with the same SHA256 is not imported twice.
- `yandex.sync` updates `sync_run`/`sync_item` idempotently by stable track identifier and run, and never deletes local records when a favorite disappears.
- Schema migration and bulk path changes require a backup, stopped writers and verification against the existing database.

## 6. Errors and Retry

### API Error Format

```json
{
  "type": "https://example.invalid/problems/review-conflict",
  "title": "Review state conflict",
  "status": 409,
  "detail": "Review was already resolved",
  "instance": "/api/v1/reviews/42/approve",
  "code": "review_state_conflict",
  "request_id": "req_01J..."
}
```

- `type`, `title`, `status`, `detail` and `instance` follow Problem Details.
- `code` is stable for the client and documentation; `errors` contains field validation errors without secrets.
- Main HTTP statuses: `400` invalid input or missing `Idempotency-Key`, `401`/`403` access, `404` entity not found, `409` state or idempotency conflict, `412` stale `If-Match`, `422` semantically invalid command, `500` internal error, `503` temporary SQLite or worker unavailability.
- Responses contain no tracebacks, file contents, tokens, cookies or absolute host paths.

### Worker Error Classification

- `transient`: network timeout, temporary DNS failure, `429`, external API `500`/`502`/`503`/`504`, SQLite busy, temporary I/O error. Automatic retry with exponential backoff and jitter, a per-job-type attempt limit and respect for `Retry-After` and source limits.
- `permanent`: damaged or invalid audio, missing required metadata, unsupported format, permanent schema error, invalid operation. The file goes to `quarantine` with a reason and the job finishes without endless retry.
- `conflict`: stale `revision`, already completed action, version occupied by another active file, duplicate, concurrent synchronization. The command finishes `failed_terminal` or is rejected by API with `409`/`412`; a version conflict sends the record to review, never to deletion.
- `authorization`: expired or missing token, revoked access. The job is not retried blindly; synchronization enters a state requiring user action without exposing the token or bypassing authorization.
- `restricted`: the source forbids download, DRM or licensing restriction applies. No retry; the product limitation is recorded.

After attempts are exhausted, the job becomes `failed_terminal` with a safe error and visible status in the interface. The user can fix the issue and request a manual retry. Deleting files, unique versions or the old collection is never an automatic consequence of an error or retry.

## 7. Audit and Observability

- `audit_events`: `id`, `occurred_at`, `actor_type` (`user`, `api`, `worker`, `system`), `actor_id`, `action`, `entity_type`, `entity_id`, `request_id`, `job_id`, `outcome`, `safe_details_json`.
- Events are append-only. The API does not provide audit modification or deletion.
- Audit records user decisions, job runs and retries, review status changes, import and sync results, source restrictions, and errors with code and correlation.
- `safe_details_json` strips tokens, cookies, authorization headers, signed URL query parameters, full external responses and absolute host paths.
- `import_history` remains the domain import history for the web interface; `audit_events` adds end-to-end correlation between HTTP request and job. Duplication is acceptable when each record has a distinct purpose.
- Logs are structured with `request_id`, `job_id`, `sha256`, operation type and error code. Secrets are masked at the adapter and logging boundary.
- Metrics and worker heartbeat are stored in SQLite or exposed by a local health endpoint without an external monitoring service. Log rotation and backups stay outside git.

## 8. Data Ownership

| Data | Record owner | Readers | Rules |
| --- | --- | --- | --- |
| Domain catalog: `artists`, `works`, `recordings`, `recording_artists`, `releases`, `release_tracks`, `files`, `sources`, `quality_upgrades`, `review_queue`, `import_history`, `manual_overrides` | Worker | Web/API, worker | API never modifies tables directly; changes happen only through jobs. Schema and migrations use Alembic. |
| `jobs`, `job_attempts`, `job_events` | API creates incoming rows; worker manages states and attempts | Web/API, worker | API only inserts commands and reads; worker claims and completes jobs atomically. |
| `idempotency_keys` | Web/API | Web/API | Stores HTTP command result; cleanup by TTL. |
| `audit_events` | Append-only: API and worker add events | Web/API, worker | No API updates or deletes. Secrets forbidden. |
| `sync_run`, `sync_item` and current monitor tables `yandex_playlists`, `yandex_playlist_items`, `yandex_playlist_runs`, `yandex_playlist_changes`, `yandex_playlist_acquisitions` | Worker through adapter | Web/API, worker | Removal from favorites or playlist never deletes a local file. Current monitor tables are the transitional persistence for playlist monitoring and map to the target `sync_run`/`sync_item` model during migration. |
| SQLite file `catalog.sqlite3` | Shared database with table ownership | Web/API, worker, migration | WAL, short transactions, one domain writer, backup before migration. |
| `inbox` | Producers write completed files; worker consumes | Worker, external import scripts | Temporary files are hidden; worker alone moves files and removes empty directories. |
| `library` | Worker | Navidrome, Music Assistant, worker | Only worker moves and renames; external players read. Simultaneous writer from old `music-catalog` is forbidden. |
| `quarantine` | Worker | Worker, web/API via catalog metadata | Files, `.reason.json`, validated `pending-replacement/` candidates and retained `replaced/` copies; approve/requeue moves through a job, reject does not delete. |
| Yandex Music secret and token | Deployment owner; read only by worker adapter | Worker adapter only | Outside git, not in SQLite, API, logs or audit. |
| External APIs and permitted sources | External owner | Worker adapters only | Authorized methods, limits, retry, no bypassing restrictions or DRM. |
| Compose project `media` and deployment secrets | Homelab owner | Deployment tools | Product joins existing `media` project; no new independent stack. |

## 9. Deployment and Compatibility

- One product Docker image with two entrypoints: web/API and worker. Both services join the existing `media` Compose project and share volumes and one SQLite file.
- Volumes are mounted only for `inbox`, `library`, `quarantine`, `database` and configuration; the Yandex Music secret is available only to worker.
- Web/API serves built frontend static files and `/api/v1`.
- While the existing `music-catalog` runs, it remains the sole writer of volumes and the current SQLite database. The new worker must not run in parallel on the same volumes without an ownership transfer plan, backup and migration verification.
- Target container paths remain compatible with current worker environment variables: `/music/inbox`, `/music/library`, `/music/quarantine`, `/music/database`, `/config`.
- Changes to `/opt/docker/media/compose.yml`, host services, the running `music-catalog`, bulk import and the runtime directory `/home/eugene/.local/share/music-library-comparison-hpFIHh` are not part of the design task and happen only through separate approved changes.
