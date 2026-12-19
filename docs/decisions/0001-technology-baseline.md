# ADR 0001: Technology Baseline

## Status

Accepted for the foundation stage. The frontend choices are superseded by ADR 0003. The Beets tagging and file movement choice for the new worker is superseded by ADR 0004; backend, SQLite, packaging and deployment decisions remain accepted.

## Context

A modern local service is needed for a home music library: cataloging, metadata validation, a web interface, a quality upgrade queue and Yandex Music synchronization. A Python worker based on Beets and SQLite already exists and runs in the `media` Compose project.

## Decision

- Backend: Python 3.12, FastAPI, Pydantic, SQLAlchemy 2, Alembic, SQLite WAL.
- Worker: Python, the existing catalog pipeline and Beets as a tagging and file movement tool.
- Frontend: React, TypeScript, Vite, TanStack Query, Tailwind CSS, shadcn/ui, Recharts. Superseded by ADR 0003 (Svelte 5, SvelteKit, Tailwind CSS v4, shadcn-svelte, TanStack Svelte Query).
- Packaging: one Docker image with entrypoints for web/API and worker.
- Deployment: services join the existing `media` Compose project, with no new independent stack.
- Yandex Music: a minimal in-house implementation of the required API operations, without dependency on `yandex-music-downloader`.
- Secrets: external env or secret files only.

## Consequences

- The web interface and API share one catalog database.
- Heavy tasks do not block HTTP responses.
- Schema migrations are mandatory.
- Gradual migration of the current SQLite database is possible without losing history.
- Changes to the baseline stack require a new ADR.
