# Quality Passport and Lossless Upgrade Queue Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Provide quality passports, Lossy-to-Lossless upgrade candidates with known sources, safe explicit replacement that preserves recording/version/history, and audit records without transcoding or metadata inflation.

**Architecture:** Add `worker/quality_service.py` with quality validation/passport helpers, lossy candidate creation, existing-record scan and explicit `apply_quality_upgrade`. Update `CatalogDB.record_import` to create/upgrade candidates and link sources via `quality_upgrade_id`. Bring worker `SCHEMA` in sync with already-migrated v2 columns (`quality_upgrades.candidate_file_id`, `revision`, `sources.quality_upgrade_id`) via `CatalogDB.migrate`, no new Alembic revision. Add `--scan-quality` CLI. Audit replacement via `import_history`.

**Tech Stack:** Python 3.12, SQLite, unittest, ruff, GitHub Actions CI.

**Spec:** GitHub Issue #11, `docs/domain-model.md`, `docs/architecture.md` quality sections and approved design discussion.

## Global Constraints

- Quality ranks cover 24-bit Lossless, 16-bit Lossless, MP3 320 and lower Lossy.
- Every Lossy import creates an upgrade candidate with source link if known.
- Replacement preserves recording identity, version and history.
- No code path transcodes Lossy into Lossless or inflates quality metadata.
- Upgrade changes are auditable.
- Active files are never automatically deleted; old copy purged only with explicit confirmation.
- No secrets/music/databases in git; English docs/commits; Russian chat; no em/en dashes in repository files.

## Review Focus

- Quality ranks and passport validation reject inconsistent/inflated metadata and never alter measured fields.
- Lossy import creates exactly one candidate and links known source; Lossless imports create none.
- Scan is idempotent, handles existing records, links existing sources and never duplicates candidates.
- Apply upgrade validates pending candidate, same recording/version, strictly better rank, explicit delete confirmation; updates statuses/revisions and preserves recording/version/history plus audit row.
- Worker schema migration adds missing v2 columns to existing databases safely and keeps old data readable.

---

### Task 1: Worker schema alignment for quality columns

**Files:**
- Modify: `worker/catalog_core.py` (`SCHEMA`, `SCHEMA_VERSION`, `migrate`)
- Test: `worker/test_catalog_core.py` or `worker/test_quality_service.py`

- [ ] Write failing tests for fresh worker DB containing v2 quality columns and migrating old worker DB without losing data.
- [ ] Implement schema columns and ALTER migration; commit.

### Task 2: Quality passport and validation service

**Files:**
- Create: `worker/quality_service.py`
- Create: `worker/test_quality_service.py`

**Interfaces:**
- Produces: `QualityError`, `validate_quality_fields(row)`, `quality_passport(row)` and rank constants.

- [ ] Write failing tests for ranks 1-4, passport fields and rejecting inconsistent/inflated metadata.
- [ ] Implement service helpers; commit.

### Task 3: Lossy candidate creation and scan

**Files:**
- Modify: `worker/quality_service.py`, `worker/catalog_core.py`, `worker/watch_inbox.py`
- Test: `worker/test_quality_service.py`, `worker/test_catalog_core.py`

**Interfaces:**
- Produces: `ensure_lossy_candidate(db, file_id, source...)`, `scan_quality_upgrades(db)`, `list_quality_upgrades(db)` and `--scan-quality` CLI.

- [ ] Write failing tests for Lossy/Lossless import, source linking, idempotent scan and CLI.
- [ ] Implement candidate creation/scan/CLI; commit.

### Task 4: Explicit replacement and audit

**Files:**
- Modify: `worker/quality_service.py`
- Test: `worker/test_quality_service.py`

**Interfaces:**
- Produces: `apply_quality_upgrade(db, upgrade_id, new_file_id, delete_old_copy=False, confirm_delete_old_copy=False)`.

- [ ] Write failing tests for valid replacement retention/purge, recording/version/history preservation, audit row and rejection cases (wrong status/recording/rank/inconsistent metadata/no confirmation).
- [ ] Implement replacement and audit; commit.

### Task 5: Docs, verification, review, merge

**Files:** `docs/quality-upgrades.md`, `README.md`, `docs/current-state.md`

- [ ] Document ranks, passport, queue, scan CLI, replacement/audit and no-transcode guarantee.
- [ ] Full verification, review/fix/re-review, PR, CI, merge, project status.
