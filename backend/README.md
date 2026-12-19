# Backend Foundation

The `backend` package provides the foundation for the future FastAPI web/API service:

- Pydantic Settings loaded from environment variables with prefix `MLM_`.
- SQLAlchemy 2 engine and session helpers configured for SQLite WAL, foreign keys and busy timeout.
- Declarative model baseline and Alembic migration setup.
- FastAPI app factory with typed health, metadata and artists skeleton endpoints.

## Configuration

Defaults are suitable for local development; override values through environment variables or a local `.env` file that is not committed.

| Variable | Default | Purpose |
| --- | --- | --- |
| `MLM_APP_NAME` | `Music Library Manager` | Application display name |
| `MLM_ENVIRONMENT` | `development` | Environment label |
| `MLM_API_PREFIX` | `/api/v1` | API route prefix |
| `MLM_DATABASE_PATH` | `/music/database/catalog.sqlite3` | SQLite catalog file path |
| `MLM_SQLITE_WAL` | `true` | Enable SQLite WAL journal mode |
| `MLM_SQLITE_BUSY_TIMEOUT_MS` | `5000` | SQLite busy timeout in milliseconds |
| `MLM_DEBUG` | `false` | FastAPI debug mode |

The database parent directory is created automatically. Tokens and other secrets are not part of backend settings and must stay in external secret files or environment variables.

## Database migrations

Run Alembic from the repository root:

```sh
alembic upgrade head
alembic downgrade -1
```

`alembic.ini` uses the `backend/migrations` directory. Set `MLM_DATABASE_PATH` to target a specific database, or override `sqlalchemy.url` in a local Alembic configuration. Back up an existing catalog database before applying migrations.

## Running the API

```sh
uvicorn backend.main:create_app --factory --host 127.0.0.1 --port 8000
```

Available skeleton endpoints under `/api/v1`:

- `GET /health`: service and database health; returns `503` with a typed error body when SQLite is unavailable.
- `GET /meta`: API version, prefix, application name and environment. No secrets.
- `GET /artists`: paginated typed artists list using the baseline `artists` table.

The API skeleton is intentionally minimal. Catalog read models and command endpoints are implemented by later issues.

## Development and tests

Install the project with development dependencies and run tests:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e ".[dev]"
python -m pytest tests/backend
python -m unittest discover -s worker -p 'test_*.py'
```

The GitHub Actions workflow `.github/workflows/backend.yml` runs the backend pytest suite and existing worker unittest suite with Python 3.12 and no production credentials.
