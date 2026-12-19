# Version Classification and Protected Variant Behavior Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Expand the version classifier for English and Russian titles without false positives in normal titles, make version keys use base title, primary artist, version type and flags consistently, and ensure similar audio with different version keys is never auto-deleted/merged while collisions create review items with both candidates.

**Architecture:** Keep version classifier and key helpers in `worker/catalog_core.py`. Context-aware English/Russian marker patterns classify version type/flags and strip markers for base titles. `primary_artist_name` and `make_version_key` are shared by `CatalogDB.record_import` and `watch_inbox.py` collision checks. Review details for similar-version and version-collision paths contain structured `existing` and `incoming` candidates.

**Tech Stack:** Python 3.12, existing SQLite/worker pipeline, unittest, ruff, GitHub Actions CI.

**Spec:** GitHub Issue #9, `docs/domain-model.md`, `docs/metadata-pipeline.md`, user collection scan (`Апрель (акустика)` real Russian marker, `Live Fast` false-positive example).

## Global Constraints

- Classifier recognizes version types and flags without false positives in normal titles.
- Version key includes base title, primary artist, version type and flags.
- Similar audio with a different version key is never auto-deleted or auto-merged.
- Version collisions create review items with both candidates.
- Classification tests cover Russian and English titles.
- Existing metadata comparator and duplicate behavior remain compatible.
- No schema migration required; persist expanded details in existing review JSON fields.
- No secrets, music or databases in git; English docs/commits; Russian chat; no em/en dashes in repository files.

## Review Focus

- Ambiguous English/Russian words in normal titles must remain original; real markers in brackets, after dash, next to version words or at title end must classify correctly and strip to base title.
- Version key must use primary artist consistently for albumartist/different display artists and inform acoustic duplicate and collision checks.
- Similar audio with different version key must create review with both candidates and leave existing active file untouched.
- Exact version collision must create review with existing and incoming candidate details, not overwrite or merge.
- Existing metadata decision pipeline tests and duplicate behavior must stay green.

---

### Task 1: Context-aware English and Russian version classifier

**Files:**
- Modify: `worker/catalog_core.py`
- Modify: `worker/test_catalog_core.py` (or add `worker/test_version_classifier.py`)

**Interfaces:**
- Produces: expanded `classify_version(title)` using contextual marker patterns for ambiguous terms and direct patterns for unambiguous markers; base title stripping unchanged in shape.

- [ ] Write failing English/Russian classification tests including false positives (`Live Fast`, `Cover Me`, `Acoustic Hearts`, `Extended Family`, `Live Without a System`, `Концерт для скрипки`, `Акустический дождь`, `Живой город`, `Расширенный горизонт`, `Каверзный случай`) and real markers (`Апрель (акустика)`, `Песня (Ремикс)`, etc.).
- [ ] Run classifier tests and verify red.
- [ ] Implement contextual Russian/English patterns.
- [ ] Run worker and full tests; commit.

### Task 2: Primary artist and canonical version key

**Files:**
- Modify: `worker/catalog_core.py`
- Modify: `worker/watch_inbox.py`
- Modify: `worker/test_catalog_core.py` / add tests

**Interfaces:**
- Produces: `primary_artist_name(metadata_or_display) -> str`, `make_version_key(artist_or_metadata, version) -> str` in `catalog_core.py`; used by `CatalogDB.record_import` and `watch_inbox.py`.

- [ ] Write failing tests for primary artist selection from roles/display and key format `base|primary|type|sorted_flags`, including multi-artist/albumartist case.
- [ ] Verify red.
- [ ] Implement helpers and use them in `record_import` and `watch_inbox.py`; remove divergent key construction.
- [ ] Run tests; commit.

### Task 3: Protected variant review details with both candidates

**Files:**
- Modify: `worker/catalog_core.py` (`active_fingerprints`, `active_version_key_exists`)
- Modify: `worker/watch_inbox.py`
- Create: `worker/test_watch_inbox_version_protection.py`

**Interfaces:**
- Consumes: canonical version keys from Tasks 1-2.
- Produces: `review_similar_version` and `review_version_collision` details containing structured `existing` and `incoming` candidates; existing active file untouched, incoming quarantined.

- [ ] Write failing integration tests: similar audio with different version key creates review with both candidates; same-key collision creates review with both candidates; existing active file remains and no auto-merge/delete.
- [ ] Verify red.
- [ ] Implement candidate detail builders and enriched queries/details.
- [ ] Run all tests; commit.

### Task 4: Docs, full verification, review and merge

**Files:**
- Create: `docs/version-protection.md`
- Modify: `README.md`, `docs/current-state.md`

- [ ] Document classifier rules, version key contract and review candidate details.
- [ ] Full verification: ruff, backend pytest, worker unittest, frontend CI checks as applicable, diff check.
- [ ] Whole-branch review, fix/scoped re-review, PR, CI, merge, project status.
