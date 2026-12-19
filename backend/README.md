# Backend Foundation

The `backend` package provides the foundation for the future FastAPI web/API service:

- Pydantic Settings loaded from environment variables with prefix `MLM_`.
- SQLAlchemy 2 engine and session helpers configured for SQLite WAL, foreign keys and busy timeout.
- Declarative model baseline and Alembic migration setup.
- FastAPI app factory with typed health, metadata, artists and review endpoints.

## Configuration

Defaults target the container runtime path (`/music/database/catalog.sqlite3`). For host runs set `MLM_DATABASE_PATH` to a writable local path; the backend creates a missing parent directory.

Override values through environment variables or a local `.env` file that is not committed.

| Variable | Default | Purpose |
| --- | --- | --- |
| `MLM_APP_NAME` | `Music Library Manager` | Application display name |
| `MLM_ENVIRONMENT` | `development` | Environment label |
| `MLM_API_PREFIX` | `/api/v1` | API route prefix |
| `MLM_DATABASE_PATH` | `/music/database/catalog.sqlite3` | SQLite catalog file path |
| `MLM_FRONTEND_DIST_PATH` | `frontend/build` | Built SvelteKit static frontend directory |
| `MLM_SQLITE_WAL` | `true` | Enable SQLite WAL journal mode |
| `MLM_SQLITE_BUSY_TIMEOUT_MS` | `5000` | SQLite busy timeout in milliseconds |
| `MLM_WORKER_STALE_SECONDS` | `300` | Heartbeat age threshold before `/health` reports worker `stale` |
| `MLM_DEBUG` | `false` | FastAPI debug mode |

The database parent directory is created automatically. Tokens and other secrets are not part of backend settings and must stay in external secret files or environment variables.

## Database migrations

Run Alembic from the repository root, setting a host database path when outside the container:

```sh
MLM_DATABASE_PATH=/tmp/mlm/catalog.sqlite3 alembic upgrade head
MLM_DATABASE_PATH=/tmp/mlm/catalog.sqlite3 alembic downgrade -1
```

`alembic.ini` uses the `backend/migrations` directory and leaves `sqlalchemy.url` empty by default. Target selection precedence is:

1. A non-empty `sqlalchemy.url` set explicitly on the Alembic config.
2. Otherwise `Settings.database_url` from `MLM_*` environment variables or local `.env`.

The initial migration adopts an existing compatible `artists` table from the current worker catalog by stamping the baseline without recreating it. Incompatible existing tables are rejected before Alembic creates `alembic_version`. Downgrading the baseline refuses to drop `artists` from an existing worker catalog that has `schema_meta`. Revision `0005_worker_runtime` adds `worker_heartbeats`, cancels duplicate active legacy `ingest.process` rows sharing an `entity_id` (keeping the oldest) and creates the unique active ingest snapshot index; downgrade drops only the table and index. Back up an existing catalog database before applying migrations.

## Running the API

For host runs set a writable local database path, for example `/tmp/mlm/catalog.sqlite3`:

```sh
MLM_DATABASE_PATH=/tmp/mlm/catalog.sqlite3 \
  uvicorn backend.main:create_app --factory --host 127.0.0.1 --port 8000
```

Available endpoints under `/api/v1`:

- `GET /health`: service, database and worker health. Response keeps `status`, `database`, `app_name` and `environment` and adds `worker` with `status` (`ready`, `busy`, `stale` or `offline`), `worker_id`, `heartbeat_at`, `current_job_id`, `current_job_type`, `last_success_job_id`, `last_success_job_type` and `last_success_at`. A fresh idle heartbeat is `ready`, a fresh heartbeat with a current job is `busy`, a heartbeat older than `MLM_WORKER_STALE_SECONDS` is `stale`, and a missing heartbeat row/table, unreadable timestamp, fresh `stopped` row or unavailable database is `offline`. SQLite unavailability returns `503` with a typed error body and `worker.status='offline'`; worker state never turns a reachable database into `503`. Responses contain no paths, payloads, tokens or raw errors.
- `GET /meta`: API version, prefix, application name and environment. No secrets.
- `GET /artists`: paginated typed artists list using the baseline `artists` table.
- `/reviews`: list/detail and `approve`, `reject`, `requeue` commands with idempotency keys and `If-Match` revisions, documented in [review-workflow.md](../docs/review-workflow.md).

When `MLM_FRONTEND_DIST_PATH` points to a built SvelteKit `frontend/build` directory containing `index.html`, FastAPI also serves static assets and uses `index.html` as the SPA fallback for client routes while returning 404 for unknown `/api` paths. Library, quality and sync read/command endpoints remain future work. Worker job runtime and heartbeat contract details are in [job-runtime.md](../docs/job-runtime.md).

## Development and tests

Install the project with development dependencies and run tests:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e ".[dev]"
python -m pytest tests/backend
python -m unittest discover -s worker -p 'test_*.py'
```

The GitHub Actions workflow `.github/workflows/backend.yml` runs the backend pytest suite, including worker health and migration v5 coverage, and the existing worker unittest suite with Python 3.12 and no production credentials.
