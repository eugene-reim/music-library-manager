# SvelteKit Frontend Foundation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [x]`) syntax for tracking.

**Goal:** Create a tested Svelte 5/SvelteKit static SPA foundation with Tailwind/shadcn-svelte tokens, TanStack Svelte Query, routing, app shell, theme, typed API client and FastAPI static serving for Issue #5.

**Architecture:** A `frontend` SvelteKit app builds to a static SPA directory with `adapter-static`. FastAPI serves that directory with SPA fallback when configured and leaves `/api` routes untouched. Vitest and Svelte Testing Library cover API client, theme state and shell smoke tests.

**Tech Stack:** Svelte 5, SvelteKit, TypeScript, Vite, Tailwind CSS v4, shadcn-svelte conventions, `@tanstack/svelte-query`, ESLint, `svelte-check`, Vitest, Svelte Testing Library, jsdom.

**Spec:** GitHub Issue #5 and ADR 0003.

## Global Constraints

- Repository docs and commits in English; chat with the user is Russian.
- No secrets, tokens, music, SQLite databases or runtime reports in git.
- Build output is ignored; FastAPI serves the built static SPA in production.
- Do not modify worker behavior or runtime volumes.
- Lint, typecheck, test and build commands must be documented and pass locally.
- No separate production Node server or new Compose stack.

## Review Focus

- Typed API client must surface safe `ApiError` messages and never leak response bodies.
- Theme must resolve system preference and persist explicit light/dark choice, with safe fallbacks in test environments.
- App shell navigation must expose all planned sections and be accessible on narrow screens.
- Static SPA fallback must serve client routes, assets and `/` while returning 404 for unknown `/api` paths.
- Frontend checks must run cleanly without a live backend.

---

### Task 1: Scaffold SvelteKit static SPA tooling

**Files:** `frontend/package.json`, `frontend/svelte.config.js`, `frontend/vite.config.ts`, `frontend/tsconfig.json`, `frontend/eslint.config.js`, `frontend/src/app.html`, `frontend/src/app.d.ts`, `frontend/src/routes/+layout.ts`, `frontend/src/routes/+layout.svelte`
**Test:** `frontend/src/lib/theme.test.ts`

- [x] Install dependencies and configure static adapter, TypeScript, ESLint and Vitest.
- [x] Add failing theme/API tests and verify red.
- [x] Commit tooling baseline.

### Task 2: Add Tailwind/shadcn-svelte tokens, theme state and API client

**Files:** `frontend/src/app.css`, `frontend/src/lib/utils.ts`, `frontend/src/lib/api/client.ts`, `frontend/src/lib/theme.svelte.ts`, `frontend/src/lib/components/ui/button.svelte`
**Test:** `frontend/src/lib/api/client.test.ts`, `frontend/src/lib/theme.test.ts`

- [x] Implement design tokens, `cn`, button, theme controller and typed API client.
- [x] Verify tests, lint and typecheck.
- [x] Commit.

### Task 3: Add app shell, pages and routing smoke tests

**Files:** `frontend/src/routes/+page.svelte`, `frontend/src/routes/library/+page.svelte`, `frontend/src/routes/reviews/+page.svelte`, `frontend/src/routes/quality/+page.svelte`, `frontend/src/routes/yandex/+page.svelte`, `frontend/src/routes/service/+page.svelte`, `frontend/src/lib/components/app-shell.svelte`, `frontend/src/lib/components/placeholder-page.svelte`, `frontend/src/lib/pages/overview-page.svelte`
**Test:** `frontend/src/lib/components/app-shell.test.ts`, `frontend/src/lib/pages/overview-page.test.ts`

- [x] Write failing smoke tests for navigation, theme toggle and API meta status.
- [x] Implement shell, pages and Query provider.
- [x] Verify tests, lint, typecheck and build.
- [x] Commit.

### Task 4: Serve SvelteKit build from FastAPI

**Files:** `backend/config.py`, `backend/main.py`, `backend/README.md`, `tests/backend/test_config.py`, `tests/backend/test_api.py`

- [x] Write failing tests for configurable frontend build path, `/`, assets, SPA route fallback and unknown `/api` 404.
- [x] Implement safe static/SPA serving and settings field.
- [x] Run backend and worker suites.
- [x] Commit.

### Task 5: Documentation and full verification

**Files:** `frontend/README.md`, `README.md`, `docs/architecture.md`, `docs/decisions/0001-technology-baseline.md`, `docs/superpowers/plans/2026-12-19-frontend-foundation.md`

- [x] Document commands, static serving and new stack.
- [x] Run frontend lint, typecheck, tests, build and backend/worker suites.
- [x] Commit.
