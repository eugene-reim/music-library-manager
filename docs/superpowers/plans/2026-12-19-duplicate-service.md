# Duplicate Detection Service Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Extract exact SHA256 and Chromaprint duplicate detection into a configurable shared service, persist decisions with matched file/similarity/coverage/offset in a `duplicate_checks` table, integrate it with imports, and add recomputation for existing records.

**Architecture:** `worker/duplicate_service.py` owns `DuplicateConfig` (env-configurable thresholds), Chromaprint comparison with offsets, duplicate policy decisions and recomputation. Alembic revision `0003_duplicate_checks` and worker `SCHEMA` add `duplicate_checks`. `CatalogDB` exposes persistence helpers. `watch_inbox.py` uses the service for exact/acoustic duplicate checks and exposes `--recompute-duplicates`. Active library files are never moved or deleted by checks or recomputation.

**Tech Stack:** Python 3.12, numpy, SQLite, Alembic, unittest, ruff, GitHub Actions CI.

**Spec:** GitHub Issue #10, `docs/domain-model.md`, `docs/version-protection.md` and the approved design discussion.

## Global Constraints

- Exact SHA256 duplicates are rejected before library/beets move.
- Chromaprint comparison handles small offsets and threshold configuration.
- Same-version duplicates and similar different versions follow different policies.
- Results are persisted with matched file, similarity, coverage and offset.
- Recomputation is possible for existing records; it never moves/deletes files.
- Active files are never auto-deleted or auto-merged.
- Schema changes require migration and tests on fresh and existing worker catalog copies.
- No secrets, music or databases in git; English docs/commits; Russian chat; no em/en dashes in repository files.

## Review Focus

- Exact duplicate checks happen before any destination move and persist matched file identity.
- Configurable thresholds/env parsing reject invalid values and change decisions deterministically.
- Offset comparison finds small positive/negative shifts and honors threshold/scan settings.
- Same-version vs different-version policies and persisted fields match the contract.
- Recompute scans existing active files, persists results without moving files and remains idempotent-safe.
- Migration 0003 upgrades fresh/worker catalogs, downgrades cleanly and keeps old worker reads compatible.

---

### Task 1: Configurable fingerprint comparison service

**Files:**
- Create: `worker/duplicate_service.py`
- Create: `worker/test_duplicate_service.py`
- Modify: `worker/catalog_core.py` (re-export compare_fingerprints for compatibility)
- Modify: `worker/watch_inbox.py` (use service compare)

**Interfaces:**
- Produces: `DuplicateConfig`, `DuplicateConfig.from_env()`, `compare_fingerprints(left, right, config=None, max_offset=None, coarse_step=None)`.

- [ ] Write failing tests for configurable thresholds/env validation, small offsets, unrelated fingerprints and backward-compatible comparison keys.
- [ ] Verify red; implement service config and comparison; keep catalog_core re-export.
- [ ] Run worker/full tests; commit.

### Task 2: `duplicate_checks` schema and persistence

**Files:**
- Create: `backend/migrations/versions/0003_duplicate_checks.py`
- Modify: `worker/catalog_core.py` (`SCHEMA`, `CatalogDB` add/list methods)
- Modify: `tests/backend/test_migration_v2.py` / `test_migrations.py` expectations
- Test: `tests/backend/test_migration_v3.py`

**Interfaces:**
- Produces: `duplicate_checks` table with decision/reason/source, incoming sha/path/version key, matched file/recording IDs, similarity/coverage/offset/overlap/score/same_version/details; `CatalogDB.add_duplicate_check`, `duplicate_checks`.

- [ ] Write failing migration tests for fresh upgrade, worker copy upgrade with old data and downgrade.
- [ ] Verify red; implement migration, worker schema and DB methods; update head expectations.
- [ ] Run tests; commit.

### Task 3: Service duplicate decisions and import integration

**Files:**
- Modify: `worker/duplicate_service.py`
- Modify: `worker/watch_inbox.py`
- Create/modify tests: `worker/test_duplicate_service.py`, `worker/test_watch_inbox_duplicate_service.py`

**Interfaces:**
- Produces: `find_exact_duplicate`, `evaluate_duplicate`, `record_duplicate_result`; decisions `duplicate_exact`, `duplicate_acoustic`, `review_similar_version`, `review_possible_duplicate`, `no_match`.

- [ ] Write failing tests for policies, persisted fields, exact duplicate before import, same/different version paths and review details.
- [ ] Verify red; implement service policies and integrate `watch_inbox.py` (keep existing candidate details).
- [ ] Run tests; commit.

### Task 4: Recompute existing records and CLI flag

**Files:**
- Modify: `worker/duplicate_service.py`
- Modify: `worker/watch_inbox.py`
- Test: `worker/test_duplicate_service.py` / `worker/test_watch_inbox_duplicate_service.py`

**Interfaces:**
- Produces: `recompute_duplicates(db, config=None)` returning persisted duplicate results with source `recompute`; CLI `--recompute-duplicates`.

- [ ] Write failing tests using multiple active files with stored fingerprints, including same-version and different-version conflicts, no file movement, persisted source/results and repeated-safe behavior.
- [ ] Verify red; implement recompute and CLI mode.
- [ ] Run tests; commit.

### Task 5: Docs, full verification, review and merge

**Files:**
- Create: `docs/duplicate-service.md`
- Modify: `README.md`, `docs/current-state.md`, `docs/catalog-migration.md`

- [ ] Document thresholds/env vars, policies, persisted fields, recompute command and migration 0003.
- [ ] Full verification: ruff, backend/repository pytest, worker unittest, frontend if touched, diff check.
- [ ] Whole-branch review, fix/scoped re-review, PR, CI, merge, project status.
