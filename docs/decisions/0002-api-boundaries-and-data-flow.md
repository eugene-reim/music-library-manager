# ADR 0002: API Boundaries, Background Jobs and Data Ownership

## Status

Accepted for the foundation stage.

## Context

ADR 0001 fixed the stack: FastAPI, SQLite WAL, React, one Docker image with different entrypoints and deployment in the existing `media` Compose project. We need to define which components own HTTP, files, the catalog, external APIs, background operations and audit. The existing `music-catalog` already writes to SQLite and the `inbox`, `library`, `quarantine` volumes, so the new architecture must prevent concurrent writes and data loss during the transition.

## Decision

- Web/API and worker are separated by responsibility. Web/API serves `/api/v1`, returns read models and accepts commands. Worker is the sole writer of the domain catalog and file volumes.
- Commands requiring file operations or external calls become durable SQLite jobs. API creates the job, idempotency key and audit event in one short transaction and returns `202 Accepted`.
- One SQLite file in WAL mode is used with logical table ownership. Domain tables are written by worker; web/API reads them and writes only commands, idempotency and incoming audit. No separate broker or second queue database is introduced.
- Worker claims jobs atomically with a lease, retries only transient errors with exponential backoff, and finishes permanent errors, source restrictions and conflicts with a safe reason. `audit_events` is append-only without secrets.
- Yandex Music and MusicBrainz are reachable only by worker through adapters. The minimal Yandex Music client uses the user's authorized APIs, respects limits and never bypasses DRM or access restrictions. Only worker reads the token from an external secret file or environment.
- File exchange uses `inbox`, `library`, `quarantine` volumes. Producers write completed files to `inbox` only through a temporary name and atomic rename. Worker moves files and maintains the catalog, quarantine reasons and history.
- Removing a track from Yandex Music favorites is recorded as an intent change and never deletes the local file. Unique versions and the old collection are not deleted automatically.
- The product deploys to the existing `media` Compose project as two services from one image with different entrypoints. No new independent Compose stack is created. The old `music-catalog` remains the sole writer until a separately approved transition.

## Considered Alternatives

- Direct catalog and file writes from web/API. Rejected: mixes HTTP with long operations and creates races with worker on SQLite and files.
- A separate external queue or broker. Rejected: complicates local deployment and offers no benefit for a single node. SQLite with leases and unique keys is sufficient for a home library workload.
- A separate Yandex Music microservice. Rejected: adds a network boundary, another secret and a container without benefit for a local product. An adapter library inside worker keeps token isolation and external calls contained.
- A new database only for jobs. Rejected: requires reconciling state across two stores. One SQLite database with logical table ownership is simpler for transactions and backups.

## Consequences

- HTTP responses stay fast; long import, synchronization and download operations run in worker.
- The UI must handle asynchronous commands: `202`, `job_id`, status polling or updates, and `409`/`412` responses.
- Repeated requests and job executions are idempotent; partial failures recover from catalog and file state.
- Every schema change requires an Alembic migration, backup and verification against the existing database.
- The new worker must not run in parallel with the existing `music-catalog` on the same volumes and database. Migration requires a separate plan, stopping the old writer, backup and post-switch verification.
- Detailed endpoints, job types, error format, retry and ownership matrix are defined in [docs/api-contracts.md](../api-contracts.md).
