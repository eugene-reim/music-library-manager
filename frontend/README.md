# Frontend

The `frontend` package is the Svelte 5 and SvelteKit static SPA foundation for the Music Library Manager web interface.

## Stack

- Svelte 5 and SvelteKit with `@sveltejs/adapter-static`
- TypeScript with `svelte-check`
- Tailwind CSS v4 and shadcn-svelte design tokens
- `@tanstack/svelte-query` for server state
- Vitest, Svelte Testing Library and jsdom
- ESLint with `eslint-plugin-svelte`

ADR 0003 records why SvelteKit was selected for the frontend.

## Development

Node.js 22.17 or newer is required by SvelteKit 3.

```sh
cd frontend
npm ci
npm run dev
```

The Vite development server proxies `/api` requests to FastAPI at `http://127.0.0.1:8000`.

## Checks

```sh
npm run lint
npm run typecheck
npm test
npm run build
```

`npm run build` writes the static SPA to `frontend/build` with `index.html` as fallback, `_app/immutable` assets and no separate production Node server. The directory is ignored by git.

## Production serving

FastAPI serves `frontend/build` through `MLM_FRONTEND_DIST_PATH` (default `frontend/build`). It serves existing files and `_app` assets directly, falls back to `index.html` for client-side routes such as `/library`, and reserves `/api` paths for backend responses.

## Structure

- `src/routes`: SvelteKit pages for overview, library, review, quality, Yandex Music and service status.
- `src/lib/api`: typed API client for `/api/v1`.
- `src/lib/components`: app shell, theme provider, buttons and placeholders.
- `src/lib/theme.svelte.ts`: light, dark and system theme state with persistence.
- `src/app.css`: Tailwind import and shadcn-svelte design tokens.
- `components.json`: shadcn-svelte component aliases and token configuration.
