# Catalog Schema v2 Migration Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add Alembic migration `0002_catalog_v2` that extends the existing worker catalog schema with target domain entities, optimistic revision fields, quality candidate links, source coverage, sync history and invariant indexes while preserving existing worker data and readability.

**Architecture:** A single additive Alembic migration revision on top of `0001_initial` creates missing target tables and extends existing worker tables in place. `sources` is rebuilt to allow linking to files, quality upgrades or sync items while preserving existing rows. New `sync_run` and `sync_item` tables are populated from legacy `yandex_*` monitor tables without modifying or dropping those tables. Partial unique indexes enforce one active file and one pending replacement per recording. Downgrade reverses structural changes and keeps legacy data; backup/restore remains the primary rollback path.

**Tech Stack:** Python 3.12, SQLAlchemy 2, Alembic, SQLite (WAL, partial unique indexes, ALTER TABLE), pytest, existing worker `CatalogDB` schema.

**Spec:** GitHub Issue #7, `docs/domain-model.md`, `docs/api-contracts.md` and the approved design discussion.

## Global Constraints

- Cover works, recordings, releases, files, sources, review, quality and sync entities.
- Migration from the current worker catalog schema is tested on a copy with data.
- Backup and rollback path is documented.
- Unique constraints protect one active physical file per recording and one pending replacement candidate per recording.
- Existing worker data remains readable after migration, and old worker queries/inserts keep working with added defaults and nullable columns.
- No live database is touched; migration applies only via explicit operator action after backup.
- No secrets, music, SQLite databases or backups in git.
- Repository docs and commits in English; chat in Russian; no em/en dashes in repository files.
- Operational job/idempotency/audit tables are out of scope and remain for issues #12/#14.

## Review Focus

- Existing worker catalog rows in every old domain and `yandex_*` table must survive upgrade unchanged and remain readable through old table and column names.
- Duplicate active files or pending replacement candidates in an existing database must stop the migration with a clear error and no destructive fix.
- New unique indexes must allow replacing an active file after status changes while rejecting two active or two pending replacement rows for one recording.
- Legacy monitor runs/items must be mapped into `sync_run`/`sync_item` without losing history or altering old monitor tables, including removed/unavailable/review/download cases.
- Downgrade must not silently drop data that cannot fit old NOT NULL columns; backup restore and Alembic downgrade behavior must be documented.

---

### Task 1: Core domain schema migration and compatibility tests

**Files:**
- Create: `backend/migrations/versions/0002_catalog_v2.py`
- Create: `tests/backend/test_migration_v2.py`
- Modify: `tests/backend/test_migrations.py` (head revision expectations if needed)

**Interfaces:**
- Produces: Alembic revision `0002_catalog_v2` (down_revision `0001_initial`) with table/column/index definitions for all domain tables, `files.revision`, `review_queue.revision`, `quality_upgrades.candidate_file_id`/`revision`, rebuilt `sources`, and partial unique indexes.

- [ ] Write failing tests for fresh upgrade schema, existing worker catalog with full sample data, revisions, unique active/pending constraints, source rebuild and old worker reads.
- [ ] Run migration tests and verify red.
- [ ] Implement `0002_catalog_v2` upgrade core table creation/extension and preflight duplicate checks.
- [ ] Run tests and verify green.
- [ ] Commit.

### Task 2: Sync entities migration

**Files:**
- Modify: `backend/migrations/versions/0002_catalog_v2.py`
- Modify: `tests/backend/test_migration_v2.py`

**Interfaces:**
- Produces: `sync_run` and `sync_item` tables with check constraints, unique partial indexes and mapping from legacy `yandex_playlist_runs`, `yandex_playlist_items`, `yandex_playlists` and `yandex_playlist_acquisitions`.

- [ ] Write failing tests for legacy run/item mapping, statuses, counters, old table preservation and sync constraints.
- [ ] Run tests and verify red.
- [ ] Implement sync tables and legacy data mapping in migration.
- [ ] Run tests and verify green.
- [ ] Commit.

### Task 3: Downgrade and rollback tests

**Files:**
- Modify: `backend/migrations/versions/0002_catalog_v2.py`
- Modify: `tests/backend/test_migration_v2.py`
- Modify: `tests/backend/test_migrations.py`

**Interfaces:**
- Consumes: `0002_catalog_v2` upgrade.
- Produces: safe downgrade to `0001_initial` with clear refusal when new non-null-incompatible sources exist; removes new tables/indexes/columns and restores sources old shape.

- [ ] Write failing tests for fresh downgrade, worker-copy downgrade and refusal on source without file_id.
- [ ] Implement downgrade.
- [ ] Run full migration tests and verify green.
- [ ] Commit.

### Task 4: Documentation

**Files:**
- Create: `docs/catalog-migration.md`
- Modify: `README.md`
- Modify: `docs/current-state.md`

- [ ] Document schema v2 coverage, backup steps, writer stop, migration command, verification queries, rollback by backup restore and Alembic downgrade limitations.
- [ ] Link docs and update current state.
- [ ] Commit.

### Task 5: Full verification and review

- [ ] Run backend/repository pytest, worker unittest, ruff, frontend checks if touched, `git diff --check`.
- [ ] Perform whole-branch review and scoped re-review if needed.
- [ ] Push, open PR with review verdict, wait CI, merge, update project status.
