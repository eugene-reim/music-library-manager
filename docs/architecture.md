# Architecture

## Purpose

The target architecture evolves the existing local cataloging worker into a single service with a web interface, API, background jobs and Yandex Music favorites synchronization. The product is deployed in the existing `media` Compose project and does not create an independent stack.

Detailed contracts for the API, jobs, errors, retry, audit and data ownership are defined in [api-contracts.md](api-contracts.md). Accepted decisions are recorded in [ADR 0002](decisions/0002-api-boundaries-and-data-flow.md), and the technology baseline is in [ADR 0001](decisions/0001-technology-baseline.md).

## Current foundation

The `music-catalog` cataloging worker currently runs in the `media` Compose project on the server. The new worker imports and moves files with its own path contract and Mutagen tag writer, and uses a separate catalog SQLite database. Beets is not part of the new worker runtime.

Current pipeline:

```text
inbox
  -> file stabilization
  -> FFprobe and full FFmpeg decoding with -xerror
  -> SHA256 and Chromaprint
  -> version classification
  -> exact and acoustic duplicate checks
  -> MusicBrainz or manual confirmation
  -> Mutagen: write clean tags
  -> safe move into the canonical library path
  -> catalog.sqlite3
```

Questionable records, damaged files and duplicates go to `quarantine` and `review_queue`. The current worker remains the sole owner of runtime volumes and the database until a separately approved transition to the new architecture.

The repository also contains foundation pieces already merged on `main`: the standalone Yandex Music playlist monitor CLI (OAuth Device Flow, snapshot diffs, one-way acquisition into `inbox`), the Yandex Music favorites snapshot/diff engine (`worker/yandex_favorites.py`, migration `0006_favorites_snapshot`) and matching/review engine (`worker/yandex_matching.py`, migration `0007_yandex_matching`, worker schema v8) for atomic manual and scheduled snapshots, confidence/evidence matching, synchronization reviews and manual invalidation without touching local files, the initial `backend` package (Pydantic settings, SQLite WAL engine helpers, SQLAlchemy/Alembic baseline and typed FastAPI endpoints) and the worker job runtime that persists `ingest.process` and `review.apply` jobs with leases, retries, move-intent reconciliation and heartbeats. Missing-track acquisition (#18), API/job scheduler integration (#19), the full product API, web UI and Compose service wiring are still future work; see [yandex-favorites.md](yandex-favorites.md) and [yandex-favorites-matching.md](yandex-favorites-matching.md).

## Target components

```text
+---------------------------+
| SvelteKit web interface   |
| (browser, /api/v1)        |
+-------------+-------------+
              |
+-------------v-------------+
| Web/API (FastAPI)         |
| - catalog read models     |
| - review commands         |
| - jobs and idempotency    |
| - audit intake            |
+------+--------------+-----+
       | read         | write intents/jobs/audit
+------v--------------v-----+
| SQLite WAL catalog        |
| domain and operational    |
| tables, Alembic           |
+------+--------------+-----+
       | read/claim   | state/audit
+------v--------------v-----+
| Worker process            |
| - inbox pipeline          |
| - review apply            |
| - quality/sync/fetch jobs |
| - sole file writer        |
+---+--------+----------+---+
    |        |          |
    v        v          v
 Music/inbox  Music/library  Music/quarantine
    ^
    | atomic handoff of a complete file
+---+---------------------+
| Worker adapters:        |
| Yandex Music, MusicBrainz|
+-------------------------+
```

### Web UI

- Svelte 5, SvelteKit in static SPA mode, TypeScript, Tailwind CSS v4, shadcn-svelte tokens and `@tanstack/svelte-query`.
- Static files are built into `frontend/build` and served by web/API; no separate production Node.js server is used.
- Talks only to `/api/v1`, does not read SQLite or files and does not store the Yandex Music token.
- Pages: overview, library, import review queue, quality upgrades, Yandex Music, service status.

### Web/API

- FastAPI, Pydantic, SQLAlchemy 2.
- Serves catalog read models and accepts user commands.
- Validates requests, checks `If-Match`/`revision`, and writes `idempotency_keys`, incoming `jobs` and `audit_events` in short transactions.
- Returns `202 Accepted` for commands that require background processing.
- Does not run long imports, decoding, synchronization or external API calls.
- Does not modify catalog domain tables or file volumes directly. Changes happen through worker jobs.

### Worker

- Python 3.12, the existing audio pipeline, an in-house library path contract and safe importer, Mutagen for tags, FFprobe, FFmpeg with `-xerror`, SHA256 and Chromaprint through `fpcalc`.
- Sole writer of the domain catalog and `inbox`, `library`, `quarantine` volumes.
- Claims jobs from SQLite atomically with a lease, executes them idempotently and records results in the catalog, history and audit. The same persisted runtime retries transient MusicBrainz and apply failures with exponential backoff and `Retry-After`, reconciles move intents after crashes or lease expiry, and publishes a heartbeat and last successful job through `worker_heartbeats`.
- Calls MusicBrainz and Yandex Music adapters only from the worker process.
- Provides reliable file processing, crash recovery, quarantine and preservation of unique versions. Job statuses, retry policy, move-intent rollback and health fields are documented in [job-runtime.md](job-runtime.md).

### SQLite catalog and operational state

- One SQLite file in WAL mode on the `database` volume, with Alembic migrations.
- Domain tables: `artists`, `works`, `recordings`, `recording_artists`, `releases`, `release_tracks`, `files`, `sources`, `quality_upgrades`, `review_queue`, `import_history`, `manual_overrides`.
- Operational tables: `jobs`, `job_attempts`, `job_events`, `idempotency_keys`, `audit_events`, `worker_heartbeats`, `sync_run`, `sync_item`, `yandex_track_matches`, `yandex_match_invalidations`. `sync_run` and `sync_item` store playlist monitor and favorites snapshots; favorites runs use `playlist_uuid = NULL` plus `trigger_type`, `diff_json`, match confidence/evidence fields and active-favorites indexes from migrations `0006_favorites_snapshot` and `0007_yandex_matching`. `yandex_track_matches` stores stable per-track state and stored reference fingerprints, `yandex_match_invalidations` stores manual rejections, and `review_queue.review_kind = 'yandex_match'` separates synchronization reviews from file reviews.
- Domain tables are owned by worker for writing. Web/API reads them and creates only commands, idempotency keys and audit records.
- `audit_events` is append-only and is not modified through the API.
- Transactions are short; external calls and file operations do not hold the SQLite lock.
- Schema changes require a migration, backup and verification against the existing database.

### File volumes

- `inbox`: ingress zone for users, import scripts and permitted downloads. Producers write a hidden temporary file and rename it atomically. Worker claims stabilized files and moves them to `library` or `quarantine`.
- `library`: the only active library. Worker is the only writer. Navidrome and Music Assistant read the volume read-only.
- `quarantine`: files under review or with errors, plus `.reason.json`; also holds validated `pending-replacement/` candidates and retained `replaced/` copies. Worker is the only writer. An `approve`/`requeue` decision returns the file to `inbox`; `reject` does not delete the file.
- `database`: SQLite and WAL/SHM companion files; backups stay outside git.
- Writing to the same volume from both the old `music-catalog` and the new worker at the same time is forbidden. Ownership transfer happens only through a separate plan with backup and verification.

### Adapters and external sources

- The Yandex Music adapter is a minimal in-house worker library with no dependency on `yandex-music-downloader`. Its typed client contract covers authorization state, favorites, tracks, albums, download info, safe token sources/masking and retry/rate-limit handling; see [yandex-music-client.md](yandex-music-client.md).
- Only user authorization and permitted APIs are used, respecting limits and `Retry-After`.
- The token is stored in an external secret file or worker environment and never enters git, SQLite, the API, logs or audit.
- Worker fetches favorites, matches them with the catalog and downloads permitted tracks into temporary staging. The completed file atomically enters `inbox` and goes through the same import pipeline.
- MusicBrainz and other permitted sources are called only by worker through adapters. Source errors or outages never delete local files.
- Removal from favorites is recorded as user intent and never deletes the local file.

## Data flows

### Import from inbox

1. A producer places a complete file in `inbox`.
2. Worker detects file stabilization and enqueues an idempotent `ingest.process` job for the file snapshot `inbox/<relative_path>|<size>|<mtime_ns>`; the main loop claims it atomically with a lease.
3. FFprobe and full decoding validate the file, then SHA256 and Chromaprint are calculated.
4. The classifier identifies the version and flags: original, remix, acoustic, remaster, instrumental, live, radio edit, extended, slowed, sped-up and others.
5. Exact duplicates are checked by SHA256, and acoustic duplicates by Chromaprint and version.
6. MusicBrainz searches for an exact match; ambiguity, no match, a similar version or a version collision sends the record to `quarantine` and `review_queue`. Transient MusicBrainz 429/5xx or timeout errors leave the file in `inbox` and schedule a persisted retry with backoff and optional `Retry-After`.
7. An exact match gets tags through Mutagen and is safely moved into `library` under the canonical path contract without overwriting existing files. Every file move is preceded by a durable move intent that is reconciled after a crash before retry.
8. Worker updates the domain catalog, history, sources, quality and audit in short transactions, then finishes the job and updates the heartbeat last-success fields. Expected quarantine outcomes are successful job completions.

### Review decision

1. Web/API receives `approve`, `reject` or `requeue` with `Idempotency-Key` and `If-Match`.
2. The `review.apply` job, idempotency key and audit record are created in one transaction.
3. Worker claims the job atomically with a lease, verifies the current status and `revision`, applies the decision and updates the catalog/history through the shared retry runtime.
4. `approve` and `requeue` move the file from `quarantine` to `inbox` and enqueue `ingest.process`. `reject` closes the record without deleting the file.
5. Transient apply, move or reconciliation failures retry with backoff up to the review attempt limit; stale or conflicting commands fail terminally.
6. Retrying a job after a failure does not duplicate the move or history; interrupted move intents are reconciled on startup or when due before another attempt runs.

### Quality and upgrades

- Every active file receives a passport: codec, bitrate, sample rate, bit depth, duration, Lossless flag, SHA256, Chromaprint, source and quality rank.
- Quality priority: 24-bit Lossless, 16-bit Lossless, MP3 320 kbps, other available Lossy.
- Lossy files become upgrade candidates through `quality.scan` or during import.
- A candidate stores a permitted source link when known. Automatic Lossy to Lossless transcoding is forbidden.
- When a validated better same-version file arrives while an active copy exists, `ingest.process` stages it as `pending_replacement` under `quarantine/pending-replacement/...` and links it to the candidate. It never replaces the active file automatically; at most one active candidate is allowed per upgrade, recording and version, and a distinct second incoming file is quarantined as `replacement_candidate_exists` instead of overwriting the candidate link.
- Explicit `quality.apply` moves the candidate into `library`, marks the old file `replaced`, preserves recording/version/history and either retains the old physical copy under `quarantine/replaced/...` or, with explicit delete confirmation, deletes it after the new active file is verified and marks the old file `purged`. Retained replaced copies or staged candidates require explicit `file.purge` confirmation before physical deletion.

### Yandex Music synchronization

Current foundation: `worker/yandex_favorites.py` fetches favorites through the shared client, writes atomic snapshots and added/removed/re-added/renamed diffs to `sync_run`/`sync_item`, recovers stale runs and exposes standalone manual `refresh` and scheduled `run` CLI commands. `worker/yandex_matching.py` matches active favorites to active local recordings with stable Yandex ID, ISRC, metadata, version, duration and stored Chromaprint evidence, records confidence/evidence in `sync_item` and `yandex_track_matches`, routes uncertain cases to `review_queue` with `review_kind='yandex_match'`, supports manual invalidation and exposes standalone `match`/`invalidate` CLI commands. Neither engine modifies local files. Missing-track acquisition (#18) and API/job scheduler integration (#19) are not implemented yet; see [yandex-favorites.md](yandex-favorites.md) and [yandex-favorites-matching.md](yandex-favorites-matching.md). The target flow below covers the remaining steps.

1. The user or a schedule triggers `POST /api/v1/yandex/sync`; the API creates a job.
2. Worker fetches favorites and metadata through the adapter and creates `sync_run` and `sync_item` records (snapshot and diff persistence is already implemented; API and job triggering are future work).
3. Matching uses stable identifiers, ISRC, metadata, version, duration and fingerprint with persisted confidence level; uncertain matches go to review (matching engine, evidence, review kind and manual invalidation are implemented standalone; automatic job integration is future work).
4. Missing tracks appear in the interface. For a permitted source the user can request `source.fetch`.
5. Download goes only into worker staging; the completed file enters `inbox` and goes through the shared pipeline.
6. Removal from favorites is recorded in synchronization history and never deletes a local file.

## Deployment in the media Compose project

- The existing Compose project `/opt/docker/media/compose.yml` is used; no separate independent Compose stack is created.
- One Docker image is built for the product.
- Two services run from the image with different entrypoints: web/API and worker. They share volumes and one SQLite file.
- Only required directories are mounted: `inbox`, `library`, `quarantine`, `database` and configuration. The Yandex Music secret is available only to worker.
- Existing services, volumes and Navidrome/Music Assistant settings are not changed by this architecture task. Production cutover happens after library parity verification, migration and a rollback plan.
- Runtime directory `/home/eugene/.local/share/music-library-comparison-hpFIHh`, the running `music-catalog`, the homelab server and bulk import are not touched.

## Responsibility boundaries

| Component | Owns | Does not do |
| --- | --- | --- |
| Web UI | Display and user input | Does not read the database or files, does not store tokens |
| Web/API | HTTP contract, read models, commands, jobs, idempotency, audit intake | Does not write the domain catalog, move files or call external APIs |
| Worker | Domain catalog, file volumes, job execution, adapters | Does not serve HTTP or bypass source restrictions |
| SQLite | Unified catalog and operational job state | Is not audio file storage |
| `inbox`/`library`/`quarantine` | Physical audio files and quarantine reasons | Is not the source of truth for metadata |
| Yandex adapter | Authorized API calls and downloads into staging | Does not write the domain catalog, expose tokens or bypass DRM and limits |
| Compose `media` | Service placement, volumes and secrets | Does not create a new independent stack |

## Security and safety

- No tokens or cookies in git, logs, the interface, audit or public issues.
- No bypassing authentication, DRM or limits.
- Downloads are allowed only from sources that permit the requested download.
- Questionable versions and unique records are never deleted automatically; automatic merging of similar versions is forbidden.
- Deletion operations, production cutover and changes to the old collection require explicit confirmation.
- Backups are created before significant data changes; runtime data stays outside git.
