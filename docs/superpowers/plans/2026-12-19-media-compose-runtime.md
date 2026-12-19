# Media Compose Runtime Integration Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Package the backend, built frontend and current catalog worker into one non-root Docker image with web/API and worker entrypoints, plus a safe Compose fragment and deployment/rollback documentation for the existing `media` project.

**Architecture:** A multi-stage Dockerfile builds the SvelteKit static frontend on Node and installs the Python backend plus worker dependencies into a Python 3.12 runtime image. Two small entrypoint scripts start either uvicorn or `worker/watch_inbox.py` from the same image. A repo-local Compose fragment defines two services under the opt-in `mlm` profile with minimal volumes, healthchecks, restart policy and log rotation. Live host Compose changes remain a documented, separately approved operation.

**Tech Stack:** Docker/Podman, Python 3.12, FastAPI/uvicorn, SvelteKit static build, ffmpeg, Chromaprint (`fpcalc`), beets, mutagen, SQLite.

**Spec:** GitHub Issue #3, `docs/architecture.md` deployment section and the approved design discussion.

## Global Constraints

- One Docker image provides both web/API and worker entrypoints.
- Services mount only required volumes: `inbox`, `library`, `quarantine`, `database` and `config`; web mounts only `database`.
- Non-root user, configurable UID/GID, healthchecks, restart policy and log rotation are configured.
- Navidrome and Music Assistant mounts are not changed; no separate Compose stack is created.
- Do not run the new worker concurrently with the existing `music-catalog` worker.
- No secrets, tokens, music, SQLite databases or runtime logs enter the image or git.
- Migrations are not run automatically on container start.
- Repository docs and commits in English; chat with the user in Russian.
- No emojis and no em/en dashes in repository files.

## Review Focus

- Healthcheck scripts must report unhealthy for missing locks, stale unlocked files, an unreachable API and non-2xx responses, and healthy only when the process is actually alive.
- Image build must not copy runtime data, `.env` files, audio files, SQLite databases or secrets.
- The web service must not be able to write audio volumes; the worker must not receive web-only mounts; both must run as non-root.
- The Compose fragment must not start new services during a normal `media` stack restart because it uses the `mlm` profile.
- Deployment docs must clearly separate repo artifacts from the separately approved live host change and include rollback.

---

### Task 1: Add worker runtime dependencies and worker healthcheck

**Files:**
- Modify: `pyproject.toml`
- Create: `worker/healthcheck.py`
- Test: `worker/test_healthcheck.py`

**Interfaces:**
- Produces: `lock_is_held(lock_path: Path) -> bool`, `lock_path_from_env() -> Path`, `main() -> int` in `worker/healthcheck.py`.

- [ ] Write failing tests for missing lock file, unlocked file, lock held by another process and `main()` exit codes.
- [ ] Run worker tests and verify the new test fails before implementation.
- [ ] Implement `worker/healthcheck.py` and add the `worker` optional dependency group to `pyproject.toml`.
- [ ] Run worker tests and verify they pass.
- [ ] Commit.

### Task 2: Add backend healthcheck

**Files:**
- Create: `backend/healthcheck.py`
- Test: `tests/backend/test_healthcheck.py`

**Interfaces:**
- Produces: `check_health(url: str, timeout: float = 3.0) -> bool`, `main() -> int` in `backend/healthcheck.py`; default URL `http://127.0.0.1:8000/api/v1/health`, override `MLM_HEALTHCHECK_URL`.

- [ ] Write failing pytest tests using a local HTTP server for 200, 503 and unreachable URL cases plus `main()` environment handling.
- [ ] Run pytest and verify failure before implementation.
- [ ] Implement `backend/healthcheck.py`.
- [ ] Run pytest and verify it passes.
- [ ] Commit.

### Task 3: Build the single runtime image

**Files:**
- Create: `Dockerfile`
- Create: `.dockerignore`
- Create: `deploy/entrypoints/web.sh`
- Create: `deploy/entrypoints/worker.sh`

**Interfaces:**
- Produces: image commands `/usr/local/bin/mlm-web` and `/usr/local/bin/mlm-worker`; runtime paths `/app`, `/opt/venv`, `/app/frontend/build`; environment defaults for `MLM_*` and `MUSIC_*`.

- [ ] Add the multi-stage Dockerfile, `.dockerignore` and executable entrypoint scripts.
- [ ] Commit.

### Task 4: Add the media Compose fragment

**Files:**
- Create: `deploy/compose.media.yml`

**Interfaces:**
- Produces: services `music-library-web` and `music-library-worker` under profile `mlm`, image tag `${MLM_IMAGE:-music-library-manager:0.1.0}`.

- [ ] Define both services with profiles, commands, volumes, user, environment, healthchecks, restart policy and json-file log rotation.
- [ ] Validate YAML syntax and profile/service structure locally.
- [ ] Commit.

### Task 5: Document deployment and rollback

**Files:**
- Create: `docs/deployment.md`
- Modify: `README.md`
- Modify: `docs/current-state.md`

**Interfaces:**
- Consumes: image tag, entrypoints and Compose fragment from Tasks 3 and 4.

- [ ] Document image build, local smoke check, backup, adding services to `/opt/docker/media/compose.yml`, enabling only web first, keeping worker disabled until ownership transfer, explicit migration step and rollback.
- [ ] Link the deployment doc from README and update current state.
- [ ] Commit.

### Task 6: Full verification

- [ ] Run backend pytest and worker unittest suites.
- [ ] Build the image with Podman and record the result.
- [ ] Run the web container against a temp database, verify `/api/v1/health` returns 200 and `/` serves the built frontend.
- [ ] Verify container runs as non-root (`id -u` is 1000) and check image does not contain `.env`, SQLite, audio or `.git`.
- [ ] Verify git status contains only intended changes.
