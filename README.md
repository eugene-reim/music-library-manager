# Music Library Manager

A local assistant service for a home music library: cataloging, metadata validation, quality control, Yandex Music favorites synchronization and a web interface.

Status: foundation stage. The repository contains the current catalog worker with tested metadata validation, MusicBrainz confidence decisions, English/Russian version classification, protected variant review, configurable duplicate detection/recomputation, quality passport/upgrade queue and a persisted retry/lease job runtime with heartbeat health, the standalone Yandex Music playlist monitor, favorites snapshot/diff engine and favorites matching/review engine, the backend FastAPI foundation with catalog schema migrations and import review API/worker workflow, the initial SvelteKit `frontend` package, a single-container runtime image with a Compose fragment for the existing `media` project, CI with Python/frontend checks and secret scanning, and documentation for the target product. Full product screens and the target API are not implemented yet.

## What the product should do

- Accept new files through `Music/inbox`.
- Validate audio, metadata, recording versions and duplicates.
- Organize confirmed music in `Music/library` by release and year.
- Store artists, works, recordings, versions, releases, files, sources and import history.
- Show a queue of questionable imports and let users approve, reject and reprocess records in the web interface.
- Compare the local library with Yandex Music favorites and synchronize missing tracks through permitted methods.
- Show Lossy recordings that can be upgraded to Lossless, with source links.
- Display library cards and charts.
- Never delete local files when a track is removed from favorites.
- Preserve unique versions and one physical copy of a recording.

## Architecture

Planned foundation:

- Python worker and API.
- A separate catalog SQLite database in WAL mode.
- FastAPI for the API and serving the built frontend.
- Svelte 5, SvelteKit, TypeScript, Tailwind CSS and shadcn-svelte for the web interface.
- One Docker image with different entrypoints for web/API and worker.
- Deployment in the existing `media` Compose project, without a new independent stack.
- A minimal in-house Yandex Music client without a third-party downloader dependency.

Details: [docs/architecture.md](docs/architecture.md), [docs/api-contracts.md](docs/api-contracts.md), [ADR 0001](docs/decisions/0001-technology-baseline.md), [ADR 0002](docs/decisions/0002-api-boundaries-and-data-flow.md) and [ADR 0003](docs/decisions/0003-sveltekit-frontend.md).

## Repository layout

```text
backend/   FastAPI, settings, SQLAlchemy/Alembic baseline and backend tests
frontend/  SvelteKit static SPA, Tailwind/shadcn-svelte and frontend tests
worker/    current catalog worker, playlist monitor and their tests
tools/     operational bulk import scripts
docs/      vision, architecture, data model and workflow
```

## Security and data

Music, SQLite databases, backups, tokens, cookies, logs and user reports must not enter the repository. Runtime data stays outside git.

Rules: [AGENTS.md](AGENTS.md), [SECURITY.md](SECURITY.md).

## GitHub workflow

- [GitHub Project: Music Library Manager - Development](https://github.com/users/eugene-reim/projects/5)
- [GitHub Issues](https://github.com/eugene-reim/music-library-manager/issues)
- [Board workflow rules](docs/github-workflow.md)

## Documentation

- [docs/vision.md](docs/vision.md)
- [docs/architecture.md](docs/architecture.md)
- [docs/api-contracts.md](docs/api-contracts.md)
- [docs/domain-model.md](docs/domain-model.md)
- [docs/current-state.md](docs/current-state.md)
- [docs/catalog-migration.md](docs/catalog-migration.md)
- [docs/ci.md](docs/ci.md)
- [docs/deployment.md](docs/deployment.md)
- [docs/duplicate-service.md](docs/duplicate-service.md)
- [docs/metadata-pipeline.md](docs/metadata-pipeline.md)
- [docs/job-runtime.md](docs/job-runtime.md)
- [docs/quality-upgrades.md](docs/quality-upgrades.md)
- [docs/review-workflow.md](docs/review-workflow.md)
- [docs/library-contract.md](docs/library-contract.md)
- [docs/version-protection.md](docs/version-protection.md)
- [docs/github-workflow.md](docs/github-workflow.md)
- [docs/yandex-music-client.md](docs/yandex-music-client.md)
- [docs/yandex-playlist-monitor.md](docs/yandex-playlist-monitor.md)
- [docs/yandex-favorites.md](docs/yandex-favorites.md)
- [docs/yandex-favorites-matching.md](docs/yandex-favorites-matching.md)
- [backend/README.md](backend/README.md)
- [frontend/README.md](frontend/README.md)
- [ADR 0001: technology baseline](docs/decisions/0001-technology-baseline.md)
- [ADR 0002: API boundaries, background jobs and data ownership](docs/decisions/0002-api-boundaries-and-data-flow.md)
- [ADR 0003: SvelteKit frontend stack](docs/decisions/0003-sveltekit-frontend.md)
- [ADR 0004: library path and tag contract without Beets](docs/decisions/0004-library-path-and-tag-contract.md)

## Development

The current worker has its own instructions in [worker/README.md](worker/README.md). Run worker tests from the repository root:

```sh
python3 -m unittest discover -s worker -p 'test_*.py'
```

Frontend development setup, API proxy and checks are documented in [frontend/README.md](frontend/README.md):

```sh
cd frontend
npm ci
npm run lint
npm run typecheck
npm test
npm run build
```

Backend development setup, environment variables, migrations and tests are documented in [backend/README.md](backend/README.md):

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e ".[dev]"
python -m pytest tests/backend
MLM_DATABASE_PATH=/tmp/mlm/catalog.sqlite3 alembic upgrade head
```

FastAPI serves the built `frontend/build` SPA in production; no separate Node.js production server is required. CI checks, secret scanning and local reproduction commands are documented in [docs/ci.md](docs/ci.md). The single runtime image and Compose fragment for the existing `media` project are documented in [docs/deployment.md](docs/deployment.md). Full web interface screens and live host cutover will appear in later stages.
