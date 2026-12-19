# Music Library Manager

A local assistant service for a home music library: cataloging, metadata validation, quality control, Yandex Music favorites synchronization and a web interface.

Status: foundation stage. The repository contains the source code of the current catalog worker and documentation for the future product. The web interface and new architecture are not implemented yet.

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
- React, TypeScript and Vite for the web interface.
- One Docker image with different entrypoints for web/API and worker.
- Deployment in the existing `media` Compose project, without a new independent stack.
- A minimal in-house Yandex Music client without a third-party downloader dependency.

Details: [docs/architecture.md](docs/architecture.md), [docs/api-contracts.md](docs/api-contracts.md), [ADR 0001](docs/decisions/0001-technology-baseline.md) and [ADR 0002](docs/decisions/0002-api-boundaries-and-data-flow.md).

## Repository layout

```text
worker/    current catalog worker and its tests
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
- [docs/github-workflow.md](docs/github-workflow.md)
- [ADR 0001: technology baseline](docs/decisions/0001-technology-baseline.md)
- [ADR 0002: API boundaries, background jobs and data ownership](docs/decisions/0002-api-boundaries-and-data-flow.md)

## Development

The current worker has its own instructions in [worker/README.md](worker/README.md). Run tests from the repository root after installing Python dependencies:

```sh
python3 -m unittest discover -s worker -p 'test_*.py'
```

Full application architecture and launch commands will appear in later stages.
