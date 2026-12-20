# Deployment and rollback

The product runs in the existing `media` Compose project as two services from one Docker image:

- `music-library-web`: FastAPI web/API and the built SvelteKit frontend.
- `music-library-worker`: the catalog inbox pipeline.

Repository files define the image and a Compose fragment for `/opt/docker/media/compose.yml`. Changing the live host Compose file is a separate, approved operation. This repository change does not touch the running `music-catalog` service, Navidrome, Music Assistant or host audio volumes.

## Safety rules

- The new worker must never run while the existing `music-catalog` worker is running. Both write to the same `inbox`, `library`, `quarantine` and `database` volumes.
- Back up `/opt/docker/media/compose.yml` and the catalog database before changing the live Compose file or running migrations.
- Do not run migrations automatically on container start. Run them explicitly after a backup and review.
- Do not delete audio volumes during rollback. Rollback removes only the new services and restores configuration.
- Any Yandex Music token file must be mounted only into the worker after ownership transfer. Never bake tokens into the image and never expose them to the web service.

## Image build

The multi-stage `Dockerfile` builds the frontend on Node and installs the backend plus worker tools (`ffmpeg`, `fpcalc`, `mutagen`) on Python 3.12. The new worker does not include Beets. Runtime processes run as UID/GID 1000 by default; Compose overrides this with `MLM_UID` and `MLM_GID`.

```sh
docker build -t music-library-manager:0.1.0 .
```

Podman works the same way:

```sh
podman build -t music-library-manager:0.1.0 .
```

The image contains two commands:

- `/usr/local/bin/mlm-web` starts uvicorn on port 8000.
- `/usr/local/bin/mlm-worker` starts `worker/watch_inbox.py`.

## Local smoke check

Make a temporary database directory writable by the runtime UID/GID, then start the web container:

```sh
mkdir -p /tmp/mlm-smoke/database
sudo chown 1000:1000 /tmp/mlm-smoke/database
docker run --rm -d --name mlm-smoke \
  -p 127.0.0.1:18090:8000 \
  -v /tmp/mlm-smoke/database:/music/database \
  music-library-manager:0.1.0
```

With rootless Podman on an SELinux host, add `:Z` to the temporary bind mount and use `podman unshare chown 1000:1000 /tmp/mlm-smoke/database` instead of `sudo chown`. Without the label SELinux blocks writes and shows a desktop alert.

Do not add `:Z` or `:z` to shared music or database mounts in `/opt/docker/media/compose.yml` by default. Relabeling shared volumes affects other services such as Navidrome, Music Assistant and the old `music-catalog`. Follow the existing media Compose conventions and only change labels after review and approval.

Check health and the served frontend:

```sh
curl -fsS http://127.0.0.1:18090/api/v1/health
curl -fsS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:18090/
docker inspect --format '{{.Config.User}}' music-library-manager:0.1.0
docker run --rm --entrypoint id music-library-manager:0.1.0 -u
docker stop mlm-smoke
```

Expected: health response contains `"status":"ok"`, `/` returns `200`, and the effective UID is `1000`, not `0`.

## Adding services to the media Compose project

The reference fragment is `deploy/compose.media.yml`. Copy the `music-library-web` and `music-library-worker` service blocks into `/opt/docker/media/compose.yml`. Do not create a separate Compose project.

1. Back up the current Compose file:

   ```sh
   sudo cp /opt/docker/media/compose.yml \
     /opt/docker/media/compose.yml.bak-$(date +%Y%m%d-%H%M%S)
   ```

2. Back up the catalog database before any migration or data change:

   ```sh
   sqlite3 /home/eugene/Music/database/catalog.sqlite3 \
     ".backup '/home/eugene/Music/database/catalog.sqlite3.bak-$(date +%Y%m%d-%H%M%S)'"
   ```

3. Inspect ownership and permissions of the host directories before starting any service:

   ```sh
   stat -c '%u:%g %a %n' \
     /home/eugene/Music/database \
     /home/eugene/Music/database/catalog.sqlite3* \
     /home/eugene/Music/inbox \
     /home/eugene/Music/library \
     /home/eugene/Music/quarantine \
     /opt/docker/media/music-catalog/config
   ```

   Set `MLM_UID` and `MLM_GID` to match the existing owner and group used by the `media` stack. The database directory, `catalog.sqlite3` and its `-wal` and `-shm` files must be writable by `MLM_UID`, audio directories must be writable by the worker, and the config directory must allow creating `catalog-worker.lock`. The legacy `config.yaml` used by the old `music-catalog` service can remain in place; the new worker does not read it. Get separate approval before changing ownership of shared volumes.

4. Merge the services from `deploy/compose.media.yml` into `/opt/docker/media/compose.yml`.

5. Validate the merged Compose file:

   ```sh
   docker compose -f /opt/docker/media/compose.yml config >/dev/null
   ```

Both services use Compose profiles so a normal `media` stack restart does not start them:

- `music-library-web` uses profile `mlm`.
- `music-library-worker` uses profile `mlm-worker`.

Start only the web service first, after approval:

```sh
docker compose -f /opt/docker/media/compose.yml --profile mlm up -d music-library-web
```

Do not run `docker compose ... --profile mlm-worker up -d` and do not start `music-library-worker` until the old `music-catalog` worker has been stopped and volume ownership transfer has been approved separately.

### Environment variables

Set these in the shell or in a git-ignored `.env` next to `/opt/docker/media/compose.yml` when defaults do not match the host:

| Variable | Default | Purpose |
| --- | --- | --- |
| `MLM_IMAGE` | `music-library-manager:0.1.0` | Image tag used by both services |
| `MLM_DATABASE_DIR` | `/home/eugene/Music/database` | Host directory mounted as `/music/database` |
| `MLM_INBOX_DIR` | `/home/eugene/Music/inbox` | Worker inbox directory |
| `MLM_LIBRARY_DIR` | `/home/eugene/Music/library` | Worker library directory |
| `MLM_QUARANTINE_DIR` | `/home/eugene/Music/quarantine` | Worker quarantine directory |
| `MLM_CONFIG_DIR` | `/opt/docker/media/music-catalog/config` | Worker lock directory; legacy service config may remain |
| `MLM_WEB_BIND` | `127.0.0.1` | Host interface for the web port |
| `MLM_WEB_PORT` | `8090` | Host port mapped to container port 8000 |
| `MLM_UID` | `1000` | Runtime user ID for both services |
| `MLM_GID` | `1000` | Runtime group ID for both services |
| `MUSICBRAINZ_ENABLED` | `1` | Enable MusicBrainz lookup in the worker |
| `MUSIC_WORKER_ID` | `worker-1` | Worker identity stored in heartbeats and job leases |
| `MUSIC_WORKER_HEARTBEAT_SECONDS` | `10` | Heartbeat refresh interval and active job lease extension |
| `MUSIC_JOB_LEASE_SECONDS` | `900` | Lease duration for claimed worker jobs |
| `MUSIC_INGEST_MAX_ATTEMPTS` | `5` | Maximum attempts for `ingest.process` jobs |
| `MUSIC_REVIEW_MAX_ATTEMPTS` | `3` | Maximum attempts for `review.apply` jobs |
| `MLM_WORKER_STALE_SECONDS` | `300` | Web/API heartbeat age threshold before worker status becomes `stale` |

The web service mounts only `database`. The worker mounts `inbox`, `library`, `quarantine`, `database` and `config`. The worker also acquires `catalog-worker.lock` in the config directory, registers its heartbeat row, starts the heartbeat thread and marks the row `stopped` on SIGTERM or SIGINT. See [job-runtime.md](job-runtime.md) for retry and recovery rules.

The standalone favorites snapshot CLI reads `YANDEX_FAVORITES_SYNC_INTERVAL_SECONDS` (default `3600`), `YANDEX_FAVORITES_RUN_STALE_SECONDS` (default `1800`), `YANDEX_FAVORITES_CONNECTION_ID` (default `default`) and the shared Yandex Music token source variables. The standalone matching CLI reuses `YANDEX_FAVORITES_CONNECTION_ID`, `MUSIC_DATABASE_DIR`/`MUSIC_DATABASE_FILE` and needs no Yandex token because matching is local. The favorites CLIs and scheduled loop are not yet wired into the Compose worker service; see [yandex-favorites.md](yandex-favorites.md) and [yandex-favorites-matching.md](yandex-favorites-matching.md).

## Migrations

Run migrations explicitly after a database backup:

```sh
docker compose -f /opt/docker/media/compose.yml \
  --profile mlm run --rm music-library-web alembic upgrade head
```

Verify against a copy of the existing database first. The initial baseline migration adopts a compatible existing `artists` table and rejects incompatible tables. Revision `0005_worker_runtime` adds `worker_heartbeats`, cancels duplicate active legacy `ingest.process` rows sharing an `entity_id` (keeping the oldest and recording a safe `migration_duplicate` error) and creates the unique active ingest snapshot index; back up the catalog database before applying it. Revision `0006_favorites_snapshot` revises `0005_worker_runtime`, adds `sync_run.trigger_type` and `sync_run.diff_json`, the partial unique index `uq_sync_run_active_favorites` for one running favorites refresh per connection and `idx_sync_run_favorites`, and raises worker schema to v7. Revision `0007_yandex_matching` revises `0006_favorites_snapshot`, adds match confidence/evidence fields to `sync_item`, stable `yandex_track_matches`, append-only `yandex_match_invalidations`, and `review_kind`/sync references plus active synchronization review index to `review_queue`, raising worker schema to v8. Both migrations preserve existing rows and never touch local audio files; back up and verify the catalog database before applying them. See [yandex-favorites.md](yandex-favorites.md) and [yandex-favorites-matching.md](yandex-favorites-matching.md).

## Logs and health

Both services use the `json-file` driver with 10 MB rotation and 3 files. Health:

```sh
docker compose -f /opt/docker/media/compose.yml --profile mlm ps
docker logs --tail 100 <container-name>
```

- `music-library-web` healthcheck calls `GET /api/v1/health` through `python -m backend.healthcheck`.
- `music-library-worker` healthcheck checks that the worker holds `/config/catalog-worker.lock` through `/app/worker/healthcheck.py`.

`GET /api/v1/health` returns `status`, `database`, `app_name`, `environment` and a `worker` object with `status` (`ready`, `busy`, `stale` or `offline`), `worker_id`, `heartbeat_at`, `current_job_id`, `current_job_type`, `last_success_job_id`, `last_success_job_type` and `last_success_at`. A fresh idle heartbeat is `ready`, a fresh heartbeat with a current job is `busy`, a heartbeat older than `MLM_WORKER_STALE_SECONDS` is `stale`, and a missing row/table, unavailable timestamp or `stopped` row is `offline`. The endpoint still returns HTTP `503` only when SQLite is unavailable, with `worker.status='offline'`; no paths, payloads, tokens or raw errors are returned.

## Rollback

1. If the new worker was started, stop it and verify the old `music-catalog` is still the only writer before starting it again:

   ```sh
   docker compose -f /opt/docker/media/compose.yml \
     --profile mlm --profile mlm-worker rm -sf music-library-web music-library-worker
   ```

2. Restore the Compose backup. Never start the old and new workers at the same time:

   ```sh
   sudo cp /opt/docker/media/compose.yml.bak-<timestamp> \
     /opt/docker/media/compose.yml
   ```

3. Validate the restored project and restart the old catalog service:

   ```sh
   docker compose -f /opt/docker/media/compose.yml config >/dev/null
   docker compose -f /opt/docker/media/compose.yml up -d music-catalog
   docker compose -f /opt/docker/media/compose.yml ps music-catalog
   ```

   Confirm the new services are absent and `music-catalog` is running before processing music again.

4. If migrations changed the database, restore the catalog database backup only after stopping all writers and confirming the old worker is stopped. Do not delete or modify audio volumes during rollback.

The image tag is local and can remain on the host; no separate Compose stack or named volumes are created.
