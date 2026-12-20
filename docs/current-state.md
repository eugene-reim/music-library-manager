# Current State

## What already exists

- A running Docker service `music-catalog` in the `media` Compose project.
- File intake through `/home/eugene/Music/inbox`.
- FFprobe validation and full FFmpeg decoding with `-xerror`.
- SHA256, Chromaprint through `fpcalc`, version classification and unique recording protection.
- Exact and acoustic duplicate checks.
- Conservative MusicBrainz matching and a manual `metadata_review` queue.
- In-house library path contract, safe no-overwrite importer and clean tag writing through Mutagen for MP3, FLAC, M4A, OGG and Opus.
- A separate catalog SQLite database at `/home/eugene/Music/database/catalog.sqlite3`.
- An administrative CLI for listing, approving, rejecting and requeueing records.
- Batch bulk import through `bulk_import.py` and `run_bulk_all.py`.
- Standalone Yandex Music playlist monitor CLI with OAuth Device Flow, playlist diffs and one-way acquisition into `inbox`.
- Shared in-house Yandex Music client: typed authorization state, favorites, tracks, albums and download info; token loading from external file or environment with repr/log masking; bounded retries with Retry-After seconds/HTTP-date support; local-mock tests without real tokens. See [yandex-music-client.md](yandex-music-client.md).
- Yandex Music favorites snapshot/diff engine: `worker/yandex_favorites.py` persists atomic favorites snapshots and added/removed/re-added/renamed diffs in `sync_run`/`sync_item`, fences finalization against stale recovery, allows one active refresh per connection, and provides manual `refresh` and scheduled `run` CLI commands; migration `0006_favorites_snapshot` and worker schema v7 add trigger/diff columns and active-favorites indexes. See [yandex-favorites.md](yandex-favorites.md).
- Yandex Music favorites matching and review engine: `worker/yandex_matching.py` matches active favorites to active local recordings using stable Yandex ID, stored Chromaprint reference, ISRC, metadata, version and duration; persists confidence/evidence, sends uncertain or conflicting cases to `review_queue` with `review_kind='yandex_match'`, keeps matching idempotent, supports manual invalidation, and provides standalone `match`/`invalidate` CLI commands; migration `0007_yandex_matching` and worker schema v8 add match fields, stable track state, invalidations and review guards. See [yandex-favorites-matching.md](yandex-favorites-matching.md).
- Initial `backend` package: FastAPI app factory, Pydantic settings, SQLAlchemy 2/Alembic baseline, SQLite WAL configuration and typed health, meta and artists skeleton endpoints.
- Initial `frontend` package: Svelte 5/SvelteKit static SPA with Tailwind/shadcn-svelte tokens, theme toggle, navigation shell, typed API client, TanStack Svelte Query and FastAPI static serving.
- Container runtime artifacts: one multi-stage Docker image with web/API and worker entrypoints, the `deploy/compose.media.yml` fragment under opt-in profiles, and deployment/rollback documentation. Live host Compose changes are not applied yet.
- CI and repository hygiene: one GitHub Actions workflow with backend, frontend and hygiene jobs, ruff linting, repository ignore/tracked-file/workflow tests, gitleaks rules for Yandex tokens and cookies, and expanded runtime/secret ignore rules.
- Catalog schema v2 migration: Alembic revision `0002_catalog_v2` adds revision fields, quality candidate links, source links, `sync_run`/`sync_item` mapping from legacy Yandex monitor tables, and one-active-file constraints; tested on fresh, baseline and existing worker catalog copies with documented backup and rollback.
- Metadata validation and MusicBrainz enrichment: extracted into `worker/metadata_pipeline.py` with conservative tag/album/duration/version comparison, stored JSON confidence decisions with timestamp/identifiers/evidence and tested review/import integration in `worker/watch_inbox.py`.
- Version classification and protected variants: context-aware English/Russian classifier, canonical base-title/primary-artist/type/flags version key shared by catalog and worker, and `review_similar_version`/`review_version_collision` details with both existing and incoming candidates while active files stay untouched.
- Duplicate detection service: configurable Chromaprint thresholds and offset search, exact/acoustic/similar-version policies, persistent `duplicate_checks` results via Alembic revision `0003_duplicate_checks`, and `--recompute-duplicates` for existing active records.
- Quality passport and upgrade queue: validated ranks for 24-bit/16-bit Lossless and 320/lower Lossy, Lossy import candidates with linked sources, idempotent `--scan-quality`, explicit replacement preserving recording/version/history with `import_history` audit, and no transcoding or metadata inflation paths.
- Import review workflow API and worker: Alembic revision `0004_review_workflow` adds jobs/attempts/events/idempotency/audit tables; `/api/v1/reviews` list/detail/approve/reject/requeue with idempotency keys, If-Match revisions and problem+json errors; `worker/review_worker.py` atomically claims jobs, safely moves quarantine files to inbox, enforces stale/duplicate conflict handling and writes audit/history events.
- Worker job runtime and health: Alembic revision `0005_worker_runtime` adds `worker_heartbeats`, the unique active ingest snapshot index and duplicate active legacy ingest cancellation while raising worker schema to v6; `worker/job_runtime.py` provides shared atomic claims, leases, per-attempt history, retry policies with exponential backoff/jitter and `Retry-After` (maximum 86400 seconds), startup recovery and periodic expired lease recovery; `worker/watch_inbox.py` enqueues stable inbox files as `ingest.process` jobs, records ingest move intents with rollback/reconciliation, keeps files in `inbox` on MusicBrainz 429/5xx/timeout retry, runs heartbeat thread/lock/signal handling and dispatches `review.apply` jobs; `GET /api/v1/health` reports worker `ready`/`busy`/`stale`/`offline`, current job and last successful job fields; see [job-runtime.md](job-runtime.md).
- Library path and tag contract: `worker/library_contract.py` defines album, compilation and singleton paths with sanitization and replacement stability; `worker/tag_writer.py` covers MP3/FLAC/M4A/OGG/Opus with compilation flag, stale/zero cleanup and cover preservation; `worker/library_import.py` replaces Beets with tag-before-move, no-overwrite library imports.

## Where runtime data lives

Runtime data is not part of the repository and stays outside git:

- SQLite catalog database.
- Legacy Beets configuration and database of the old `music-catalog` service until cutover; the new worker does not use them.
- Queue, reports, backups and logs.
- Audio files in `inbox`, `library` and `quarantine`.

The repository contains only source code, tests and documentation. At repository creation time, bulk import was still running, so its runtime scripts and logs were not moved or stopped.

## Known limitations of the current worker

- Only strict MusicBrainz matches are accepted automatically.
- Records with incomplete tags require manual review.
- Similar versions and collisions remain in the review queue.
- New cover art is not downloaded from the internet yet.
- The web interface has its SvelteKit foundation and navigation shell; full library, review, quality and Yandex screens are not implemented yet.
- The playlist monitor is currently a standalone worker CLI and is not yet scheduled as a service in the `media` Compose project.
- Yandex Music missing-track acquisition (#18) and API/job scheduler integration (#19) are not implemented yet; the favorites snapshot and matching CLIs are standalone and not scheduled in Compose. Manual synchronization review confirmation UI/API is future work in #19/#25. See [yandex-favorites-matching.md](yandex-favorites-matching.md).
- The backend implements health, meta, artists and review endpoints; full library, quality and sync APIs are future work.
- The job runtime supports `review.apply` and `ingest.process` only; full `/api/v1/jobs` list/detail and manual retry endpoints, `quality.apply`, `quality.scan` and Yandex sync job handlers are future work. The worker runs as a single process under `catalog-worker.lock`.
- The current SQLite schema is a foundation for migration to the new model, not the final product schema.

## Immediate goal

Continue the product foundation: approve and apply the prepared runtime services and catalog schema migrations to the existing `media` Compose project after a verified backup, then continue with the next board task.
