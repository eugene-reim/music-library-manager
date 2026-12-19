# ADR 0003: SvelteKit frontend stack

## Status

Accepted. Supersedes the frontend choices in ADR 0001.

## Context

ADR 0001 selected React, TypeScript, Vite, TanStack Query and Recharts for the web interface. Before starting frontend implementation, the product owner chose a Svelte-based stack to reduce JavaScript runtime and bundle size for the local interface while keeping the backend, API contracts and deployment model unchanged. The frontend must remain a static SPA served by FastAPI inside the existing `media` Compose deployment, without a separate Node.js production server.

## Decision

- Frontend framework: Svelte 5 with SvelteKit in static SPA mode using `@sveltejs/adapter-static` and a client-side fallback `index.html`.
- Language: TypeScript with `svelte-check`.
- Styling and components: Tailwind CSS v4 with shadcn-svelte design tokens and copy-in components.
- Server state: `@tanstack/svelte-query`.
- Routing: SvelteKit filesystem routing.
- Testing: Vitest, Svelte Testing Library and jsdom; linting with ESLint and `eslint-plugin-svelte`.
- Charts: a Svelte-compatible chart library such as LayerChart/LayerCake or ECharts will be selected in the dashboard task.
- Production serving: FastAPI serves the built SvelteKit output with SPA fallback while reserving `/api` paths for backend endpoints.
- Development: Vite dev server proxies `/api` to FastAPI; secrets and business logic remain outside the frontend.

## Consequences

- The frontend avoids React runtime overhead and keeps bundle size and startup work lower while retaining typed components and query caching.
- SvelteKit provides routing, layouts, code splitting and error handling without introducing a production Node.js server.
- FastAPI remains the only backend and API owner; there is no separate frontend Compose service.
- ADR 0001 remains valid for backend, worker, SQLite, Alembic and packaging decisions; only its frontend library choices are superseded here.
- Frontend documentation, CI commands and future UI issues use Svelte conventions instead of React.
