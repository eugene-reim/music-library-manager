# Backend Foundation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Provide a tested FastAPI backend foundation with settings, SQLAlchemy 2 models, Alembic migration baseline, SQLite WAL configuration and typed health/API skeleton for Issue #4.

**Architecture:** A `backend` Python package holds a Pydantic Settings layer, SQLAlchemy 2 engine/session helpers, declarative models and a FastAPI app factory. Alembic owns the schema baseline, and a minimal GitHub Actions workflow runs backend unit and API smoke tests without production credentials.

**Tech Stack:** Python 3.12+, FastAPI, Pydantic Settings, SQLAlchemy 2, Alembic, SQLite WAL, pytest, httpx/TestClient, GitHub Actions.

**Spec:** GitHub Issue #4 and `docs/contracts` decisions from ADR 0001 and Issue #2.

## Global Constraints

- Write repository documentation and commits in English; chat with the user is Russian.
- No tokens, cookies, music, SQLite databases or runtime data in git.
- Keep SQLite WAL and database path configurable through environment variables.
- No production credentials in CI.
- Do not modify existing worker behavior or runtime volumes.

## Review Focus

- Missing or invalid environment configuration should fail clearly without creating unintended files outside the configured database path.
- Health checks must report database failure with a non-200 status rather than crashing.
- SQLite connections must apply WAL, foreign keys and busy timeout on every connection, including after pool reconnect.
- Alembic upgrade and downgrade must work against a fresh file without touching other databases.
- API smoke tests must exercise real FastAPI routing and the real SQLite database, not only route mocks.

---

### Task 1: Add project metadata and settings layer

**Files:**
- Create: `pyproject.toml`
- Create: `backend/__init__.py`
- Create: `backend/config.py`
- Test: `tests/backend/test_config.py`

**Interfaces:**
- Produces: `backend.config.Settings` with `database_path`, `database_url`, `sqlite_wal`, `sqlite_busy_timeout_ms`, `app_name`, `environment`, `api_prefix`, `debug` and `Settings.from_env()` behavior through `BaseSettings`.

- [ ] **Step 1: Write failing tests** for defaults, environment overrides, database URL generation and invalid env values.
- [ ] **Step 2: Run tests and verify failure.**
- [ ] **Step 3: Implement `pyproject.toml` and `Settings`.**
- [ ] **Step 4: Run tests and verify they pass.**
- [ ] **Step 5: Commit.**

### Task 2: Add SQLite engine, WAL configuration and session factory

**Files:**
- Create: `backend/db.py`
- Test: `tests/backend/test_db.py`

**Interfaces:**
- Produces: `create_engine_from_settings(settings)`, `create_session_factory(engine)`, `get_db(request: Request)` dependency and `Base`/engine configuration helpers.
- SQLite connections set `journal_mode=WAL` when enabled, `busy_timeout` and `foreign_keys=ON`.

- [ ] **Step 1: Write failing tests** for file creation, WAL on/off, busy timeout, foreign keys and session roundtrip against a temporary database.
- [ ] **Step 2: Run tests and verify failure.**
- [ ] **Step 3: Implement engine, connection PRAGMA listener and session factory.**
- [ ] **Step 4: Run tests and verify they pass.**
- [ ] **Step 5: Commit.**

### Task 3: Add SQLAlchemy 2 models and Alembic baseline

**Files:**
- Create: `backend/models.py`
- Create: `alembic.ini`
- Create: `backend/migrations/env.py`
- Create: `backend/migrations/script.py.mako`
- Create: `backend/migrations/versions/0001_initial.py`
- Test: `tests/backend/test_migrations.py`

**Interfaces:**
- Produces: `backend.models.Base` and baseline `Artist` model mapped to `artists`.
- Produces Alembic upgrade/downgrade using `alembic.ini` and `backend/migrations`.

- [ ] **Step 1: Write failing tests** for model metadata, Alembic upgrade creating tables and downgrade removing them, and migration config using an isolated DB URL.
- [ ] **Step 2: Run tests and verify failure.**
- [ ] **Step 3: Implement models, Alembic environment and baseline revision.**
- [ ] **Step 4: Run tests and verify they pass.**
- [ ] **Step 5: Commit.**

### Task 4: Add FastAPI app factory and typed API skeleton

**Files:**
- Create: `backend/schemas.py`
- Create: `backend/api/__init__.py`
- Create: `backend/api/v1.py`
- Create: `backend/main.py`
- Test: `tests/backend/test_api.py`

**Interfaces:**
- Produces: `create_app(settings: Settings | None = None) -> FastAPI`.
- Endpoints: `GET /api/v1/health`, `GET /api/v1/meta`, `GET /api/v1/artists`.
- Health response is typed and returns `503` when database access fails.
- Artists endpoint returns typed `ArtistListResponse` and supports `limit`/`offset` validation.

- [ ] **Step 1: Write failing API tests** for health, database failure handling, meta, typed artists list and OpenAPI schema.
- [ ] **Step 2: Run tests and verify failure.**
- [ ] **Step 3: Implement schemas, router, dependency wiring and app factory with lifespan engine disposal.**
- [ ] **Step 4: Run tests and verify they pass.**
- [ ] **Step 5: Commit.**

### Task 5: Add docs, CI workflow and final verification

**Files:**
- Create: `backend/README.md`
- Create: `.github/workflows/backend.yml`
- Modify: `docs/superpowers/plans/2026-12-19-backend-foundation.md`

- [ ] **Step 1: Document configuration, migrations, test commands and API skeleton.**
- [ ] **Step 2: Add CI workflow using Python 3.12, no production credentials, running backend pytest and worker unittest suite.**
- [ ] **Step 3: Run full tests and checks, update plan checkboxes, commit.**
