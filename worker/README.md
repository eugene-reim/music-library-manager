# Worker

The worker package runs the catalog inbox pipeline, the persisted job runtime and the review job handler. The product worker runs as `music-library-worker` in the existing Compose project `media` under the `mlm-worker` profile. No separate Compose stack is created. The older `music-catalog` service remains the live production writer until an approved cutover; the new worker must not run on the same volumes at the same time. The package also contains the standalone Yandex Music favorites snapshot/diff engine in `worker/yandex_favorites.py` and matching/review engine in `worker/yandex_matching.py`.

## Pipeline

1. A producer writes a complete file atomically into `inbox`.
2. The watcher detects a stabilized file and enqueues an idempotent `ingest.process` snapshot job (`inbox/<relative_path>|<size>|<mtime_ns>`).
3. The main loop claims the job atomically with a lease under `BEGIN IMMEDIATE`.
4. FFprobe and full FFmpeg decoding with `-xerror` validate the file.
5. `fpcalc` creates Chromaprint, and SHA256 identifies the exact file.
6. The classifier detects the version: original, remix, acoustic, slowed, sped_up, live, radio_edit, extended, remaster and other flags.
7. Exact and acoustic duplicates are checked.
8. MusicBrainz searches for an exact match by title, artist and duration. Ambiguity, no match or a similar version sends the file to review.
9. MusicBrainz 429/5xx responses and timeouts are persisted as retryable `upstream_unavailable`; the file stays in `inbox` and the job retries with backoff and optional `Retry-After`. No hidden in-process retry loop is used.
10. Every physical move to `library` or `quarantine` is preceded by a durable move intent that is reconciled after crashes or lease expiry before another attempt.
11. Tags are written through Mutagen: artist, title, album, album artist, numbers, date, compilation and MusicBrainz IDs.
12. An exact match is moved into `library` through the in-house safe no-overwrite importer.
13. The file, recording, artists, version, release, quality and history are stored in the separate catalog database, then the job is marked succeeded. Expected quarantine outcomes are successful job completions.

## Job runtime and heartbeat

`worker/job_runtime.py` is the shared persisted runtime for `ingest.process` and `review.apply` jobs; `worker/review_worker.py` uses it for review commands. The main loop dispatches both types.

- Statuses: `queued`, `running`, `succeeded`, `failed_retryable`, `failed_terminal`, `cancelled`.
- Retry policies: `ingest.process` maximum 5 attempts, base 30 seconds, max 3600 seconds; `review.apply` maximum 3 attempts, base 5 seconds, max 300 seconds.
- Backoff is exponential with bounded jitter. A valid positive `Retry-After` (seconds or HTTP date) replaces the delay and is capped at 86400 seconds.
- Environment variables: `MUSIC_WORKER_ID` (default `worker-1`), `MUSIC_JOB_LEASE_SECONDS` (default 900), `MUSIC_WORKER_HEARTBEAT_SECONDS` (default 10), `MUSIC_INGEST_MAX_ATTEMPTS` (default 5) and `MUSIC_REVIEW_MAX_ATTEMPTS` (default 3).
- Startup under `catalog-worker.lock` immediately interrupts all `running` jobs left by a previous process and reconciles ingest and review move intents before claiming new work. Periodic loop recovery handles only expired leases.
- `HeartbeatThread` refreshes `worker_heartbeats` every `MUSIC_WORKER_HEARTBEAT_SECONDS` and extends the active job lease. SIGTERM/SIGINT stop the thread and mark the row `stopped`. `GET /api/v1/health` exposes `worker.status` as `ready`, `busy`, `stale` or `offline` plus current and last successful job fields; `MLM_WORKER_STALE_SECONDS` (default 300) sets the stale threshold.
- Full contract: [job-runtime.md](../docs/job-runtime.md).

The worker process holds `/config/catalog-worker.lock` (or `$MUSIC_CONFIG_DIR/catalog-worker.lock`). The `--recompute-duplicates` and `--scan-quality` commands also acquire the same non-blocking lock and exit `1` if another worker is running.

## Locations

- Compose service: `music-library-worker` under profile `mlm-worker` in the `media` project. The legacy service is `music-catalog`.
- Entrypoint: `/usr/local/bin/mlm-worker` runs `python3 /app/worker/watch_inbox.py`.
- Database directory: `/music/database` (`MUSIC_DATABASE_DIR`), catalog file `catalog.sqlite3`.
- Music volumes: `inbox`, `library`, `quarantine`; configuration lock directory: `/config`.
- Legacy host paths of the running old service: `/home/eugene/Music/database/catalog.sqlite3` and `/opt/docker/media/music-catalog/scripts/`; the new container uses the mounted `/music/...` paths above.

## Main catalog tables

- `artists`, `recording_artists`: artists and their roles.
- `works`: works independent of a specific version.
- `recordings`: versions with `version_type`, `version_flags`, `version_key`, MBID and ISRC.
- `releases`, `release_tracks`: albums, compilations and track numbers.
- `files`: physical files, SHA256, Chromaprint, format and quality.
- `sources`: download sources.
- `quality_upgrades`: queue of Lossy recording upgrades.
- `review_queue`: records requiring review.
- `import_history`: operation history.
- Operational job tables: `jobs`, `job_attempts`, `job_events`, `idempotency_keys`, `audit_events` and `worker_heartbeats`. Worker schema version is 8; Alembic revision `0005_worker_runtime` adds heartbeats and the active ingest snapshot index, revision `0006_favorites_snapshot` adds `sync_run.trigger_type`, `sync_run.diff_json` and favorites active-run indexes, and revision `0007_yandex_matching` adds match fields to `sync_item`, `yandex_track_matches`, `yandex_match_invalidations` and synchronization fields/indexes to `review_queue`. `sync_run` and `sync_item` store playlist monitor and favorites snapshots.

## Commands

```sh
docker compose -f /opt/docker/media/compose.yml --profile mlm-worker ps music-library-worker
docker logs --tail 50 music-library-worker
docker compose -f /opt/docker/media/compose.yml --profile mlm-worker restart music-library-worker
docker exec music-library-worker python3 /app/worker/watch_inbox.py --list-review
docker exec music-library-worker python3 /app/worker/catalog_admin.py list
```

Check the catalog database after stopping or while WAL readers are acceptable:

```sh
sqlite3 -readonly /music/database/catalog.sqlite3 \
  "SELECT r.title, r.version_type, r.musicbrainz_id, f.path, f.quality_label
   FROM files f JOIN recordings r ON r.id=f.recording_id;"
```

## Manual review

The review API accepts `approve`, `reject` and `requeue` commands with `Idempotency-Key` and `If-Match`, stores a `review.apply` job and the worker applies it through the shared job runtime.

```sh
docker exec music-library-worker python3 /app/worker/catalog_admin.py approve 1 \
  --artist "Artist" --title "Title"
docker exec music-library-worker python3 /app/worker/catalog_admin.py reject 1 \
  --note "duplicate or unwanted version"
docker exec music-library-worker python3 /app/worker/catalog_admin.py requeue 1
```

`approve` stores manual metadata in `manual_overrides`, returns the file from quarantine to `inbox`, and the next ingest job imports it without querying MusicBrainz. `reject` does not delete the file; it only closes the queue record. `requeue` returns the record to automatic processing without manual metadata. The API/worker path processes review commands as jobs with retries and move-intent reconciliation; `catalog_admin.py` remains a direct administrative tool and is not the persisted review job path.

For releases, the path is `<albumartist>/<year> - <album>/<track> <title>` so tracks from one album land in one folder even when imported one by one. Compilations use `Compilations/<year> - <album>/<track> <title>`. A track without a release is imported as a single in `<artist>/<title>`. See [library-contract.md](../docs/library-contract.md) for the full path and tag rules.

## Yandex Music client

`worker/yandex_music_client.py` is the shared in-house client for the playlist monitor and future sync jobs. It provides typed account status, favorites, track, album and download methods; token loading from a strict token file or external environment secret; token/secret masking in reprs and helpers; and bounded retries honoring `Retry-After` seconds or HTTP dates. See [yandex-music-client.md](../docs/yandex-music-client.md).

## Yandex Music favorites snapshot

`worker/yandex_favorites.py` is the standalone favorites snapshot and diff engine built on the shared client. It stores atomic snapshots in `sync_run`/`sync_item`, reports added, removed, re-added and renamed tracks, fences finalization against stale recovery, allows one active refresh per connection and never touches local files. Environment variables: `YANDEX_FAVORITES_SYNC_INTERVAL_SECONDS` (default `3600`), `YANDEX_FAVORITES_RUN_STALE_SECONDS` (default `1800`), `YANDEX_FAVORITES_CONNECTION_ID` (default `default`), plus the shared Yandex Music token source variables.

```sh
python3 worker/yandex_favorites.py refresh \
  --token-file /run/secrets/yandex-music-token.json \
  --connection-id default
python3 worker/yandex_favorites.py run \
  --token-file /run/secrets/yandex-music-token.json \
  --interval 3600
```

`refresh` always performs a manual full refresh and prints a safe JSON diff report; `run` loops on the configured interval until interrupted. Full rules and options are in [yandex-favorites.md](../docs/yandex-favorites.md).

## Yandex Music favorites matching

`worker/yandex_matching.py` matches active favorites to active local recordings using stable Yandex ID links, stored Chromaprint reference, ISRC, metadata, version protection and duration. It writes confidence/evidence to `sync_item` and `yandex_track_matches`, sends ambiguous or conflicting cases to `review_queue` with `review_kind='yandex_match'`, supports idempotent reruns and manual invalidation, and never changes local audio files or catalog recordings/files. Existing file review API/worker actions reject synchronization reviews safely.

```sh
python3 worker/yandex_matching.py match --connection-id default
python3 worker/yandex_matching.py invalidate \
  --connection-id default --track-id 101:201 --recording-id 1 \
  --note "wrong local copy"
```

Matching needs no Yandex token. Full rules, schema migration `0007_yandex_matching`, worker schema v8 and evidence fields are in [yandex-favorites-matching.md](../docs/yandex-favorites-matching.md).

## Quarantine reasons

- `decode_failed`, `fingerprint_failed`, `missing_metadata`, `read_failed`;
- `duplicate_exact`, `duplicate_acoustic`;
- `review_similar_version`, `review_possible_duplicate`, `review_version_collision`;
- `metadata_review`, `import_failed`, `internal_error`.

All questionable files remain in `quarantine/<reason>/` with a `.reason.json` file and a `review_queue` record. A task-killing technical failure leaves the source in `inbox` when a retryable job fails and does not automatically delete or quarantine the file when attempts are exhausted.

## Current limitations

- Only an unambiguous exact MusicBrainz match is accepted automatically.
- Compilation releases are not selected as the primary album; such a track is imported as a single.
- Cover art is not downloaded automatically yet.
- The dedicated web review interface is not implemented yet; the review API, `catalog_admin.py` and the `review_queue` table are available.
- Job handlers exist only for `ingest.process` and `review.apply`; manual retry API and jobs list endpoints are future work.
- Yandex Music missing-track acquisition (#18) and API/job scheduler integration (#19) are not implemented yet; the favorites snapshot and matching CLIs are standalone and not scheduled in Compose. Manual synchronization review confirmation UI/API is future work in #19/#25. See [yandex-favorites-matching.md](../docs/yandex-favorites-matching.md).
- Existing `library` files are indexed on first launch without MusicBrainz requests.

## Rollback

Backups of Compose and the previous service version before an approved host change:

- `/opt/docker/media/compose.yml.bak-20261219-music-catalog-v1`
- `/opt/docker/media/music-catalog.backup-v1-20261219/`

Rollback must stop the new worker before restoring the old configuration and never run both workers at once. See [deployment.md](../docs/deployment.md).
