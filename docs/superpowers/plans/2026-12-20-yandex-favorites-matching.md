# Yandex Favorites Matching and Review Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Match active Yandex Music favorites to active local recordings/files with persisted confidence and evidence, route uncertain or conflicting cases to review, keep matching idempotent, and allow manual invalidation without touching local files.

**Architecture:** Migration `0007_yandex_matching` and worker schema v8 add match fields to `sync_item`, stable per-track state in `yandex_track_matches`, append-only invalidations in `yandex_match_invalidations`, and `yandex_match` reviews in `review_queue`. New `worker/yandex_matching.py` evaluates stable Yandex ID, stored Chromaprint reference, ISRC, metadata, version and duration, then atomically updates latest snapshot items, state, reviews and counters. Existing file review actions reject synchronization reviews.

**Tech Stack:** Python 3.12 standard library, SQLite WAL, Alembic, existing worker modules (`catalog_core`, `duplicate_service`, `yandex_favorites`, `review_worker`), unittest/pytest, ruff.

**Spec:** `docs/superpowers/specs/2026-12-20-yandex-favorites-matching-design.md`

## Global Constraints

- Python standard library and existing worker modules only; no new runtime dependency. Existing `numpy` through `duplicate_service` is allowed.
- Migration `0007_yandex_matching` revises `0006_favorites_snapshot`; worker `SCHEMA_VERSION = 8`.
- Favorites only: `playlist_uuid IS NULL`; `connection_id` default `default`, validated with the #16 safe pattern.
- Only the latest succeeded favorites run for a connection is mutable; historical runs and items are immutable. Explicit historical targets raise `ValueError`.
- Candidate local files have `files.status = 'active'`. Matching never deletes, moves, retags or rewrites audio files, files rows or recordings rows.
- Present items have links; missing/uncertain/invalidated items have NULL `recording_id` and `file_id`.
- Multiple favorites may independently match the same recording/file. Invalidation is keyed by `connection_id + track_id + recording_id` and affects only that favorite.
- `match_confidence` is `high`, `low` or `none`; NULL means not yet processed or removed snapshot history.
- Present reasons: `yandex_id_match`, `fingerprint_match`, `isrc_exact`, `metadata_exact`. Uncertain reasons include `linked_candidate_conflict`, `version_conflict`, `fingerprint_conflict`, `isrc_conflict`, `ambiguous_candidates`, `conflicting_signals`, `duration_mismatch`, `duration_unavailable`, `insufficient_metadata`. Missing reasons: `no_local_candidate`, `manual_match_invalidated`.
- Stable link identifies a recording, not a physical file. A non-invalidated active linked recording with version/fingerprint conflict enters review and does not fall through to another automatic match. A stale link with no active file is ignored.
- Chromaprint is used only against a stored reference fingerprint from a prior confident match. Strong match requires at least `duplicate_similarity` and `duplicate_coverage` from `DuplicateConfig` plus version compatibility.
- Evidence is canonical safe JSON with no tokens, secrets, raw Yandex bodies or host file paths.
- Synchronization reviews use `review_kind='yandex_match'`; existing file review API/worker actions must reject them safely.
- English docs/code/commits; no em/en dashes; Russian chat. Tests use temporary SQLite and synthetic metadata/fingerprints, never network or real tokens.

## Review Focus

1. Unrelated same-title files with disjoint artists must not block a unique exact match; overlapping artists, missing artist data or multiple compatible candidates must enter review without links. Tested in Task 2 (`test_same_title_disjoint_artist_does_not_block_unique_match`, `test_remix_and_same_title_collisions_enter_review`).
2. A non-invalidated stable Yandex link that conflicts on version or reference fingerprint must not silently switch to another recording; a link tied to a recording follows its replacement active file only when validation passes. Tested in Task 3 (`test_stable_link_follows_recording_active_file_replacement`, `test_stable_link_conflict_does_not_fall_through`).
3. Removed favorites and manual invalidations must survive new snapshots and re-adds; invalidating one favorite must not invalidate another favorite sharing the same recording. Tested in Tasks 3 and 5 (`test_removed_favorite_sets_state_removed_and_keeps_history`, `test_invalidation_persists_across_snapshots`, `test_invalidation_does_not_affect_other_favorite`).
4. Synchronization review rows must never pass through file approve/reject/requeue processing or move files. Tested in Task 4 (`test_review_api_rejects_yandex_match_kind`, `test_review_worker_rejects_yandex_match_kind`).
5. Repeated matching, review updates, removals and invalidations must remain idempotent, must not duplicate rows and must not mutate historical succeeded snapshots. Tested in Tasks 3, 4 and 5 (`test_repeated_matching_is_idempotent`, `test_review_created_once_and_updated_in_place`, `test_invalidation_is_idempotent`, `test_historical_targets_are_rejected`).

---

### Task 1: Migration 0007 and worker schema v8

**Files:**
- Create: `backend/migrations/versions/0007_yandex_matching.py`
- Modify: `worker/catalog_core.py` (`SCHEMA_VERSION`, `SCHEMA_TABLES`, `_ensure_columns`)
- Create: `tests/backend/test_migration_v7.py`
- Modify: `tests/backend/test_migrations.py`, `tests/backend/test_migration_v2.py`, `tests/backend/test_migration_v3.py`, `tests/backend/test_migration_v4.py`, `tests/backend/test_migration_v5.py`, `tests/backend/test_migration_v6.py`, `worker/test_quality_schema.py`

**Interfaces:**
- Produces migration revision `0007_yandex_matching` revising `0006_favorites_snapshot`.
- Adds `sync_item.match_confidence`, `match_reason_code`, `match_evidence_json TEXT NOT NULL DEFAULT '{}'`, `matched_at`, `match_invalidated_at`.
- Adds `review_queue.review_kind TEXT NOT NULL DEFAULT 'file' CHECK (review_kind IN ('file', 'yandex_match'))`, `sync_item_id`, `connection_id`, `track_id`.
- Creates `yandex_track_matches` with unique `(connection_id, track_id)` and columns from the spec, including nullable `reference_fingerprint BLOB` and `fingerprint_algorithm INTEGER`.
- Creates `yandex_match_invalidations` with unique `(connection_id, track_id, recording_id)`.
- Creates `uq_review_queue_active_yandex_match` on `review_queue(connection_id, track_id)` where `review_kind='yandex_match'` and `status IN ('pending','queued')`, plus `idx_sync_item_match`.
- Worker `SCHEMA_VERSION = 8`; worker catalog creates new tables/columns/indexes and upgrades older v7 catalog rows with defaults.

- [ ] **Step 1: Write failing migration/schema tests**

`tests/backend/test_migration_v7.py`:
- fresh head has all new `sync_item` and `review_queue` columns, both new tables, `uq_review_queue_active_yandex_match`, `idx_sync_item_match`, and version `0007_yandex_matching`;
- upgrade from `0006_favorites_snapshot` preserves existing `sync_run`, `sync_item` and file-review `review_queue` rows, defaults file reviews to `review_kind='file'`, defaults sync match fields to NULL/`'{}'`, enforces one active yandex review per connection/track and unique invalidations;
- downgrade to `0006_favorites_snapshot` drops only objects added by 0007 and preserves existing sync/review rows;
- opening an old worker v7 database through `CatalogDB` creates new tables, adds columns/indexes and reports schema version 8.

Update existing head assertions from `0006_favorites_snapshot` to `0007_yandex_matching` and worker schema assertions from 7 to 8 while preserving intermediate revision assertions.

- [ ] **Step 2: Run tests and verify RED**

Run: `.venv/bin/python -m pytest tests/backend/test_migration_v7.py -q`
Expected: FAIL missing revision/columns/tables/indexes and schema version 8.

- [ ] **Step 3: Implement migration and worker schema**

Create revision with idempotent table creation, `ALTER TABLE ... ADD COLUMN` checks, indexes and downgrade that drops indexes/tables first and columns last. Add new tables/columns/indexes to `worker/catalog_core.py` and `_ensure_columns` entries for new `sync_item` and `review_queue` columns.

- [ ] **Step 4: Run migration/schema tests GREEN**

Run: `.venv/bin/python -m pytest tests/backend/test_migration_v7.py tests/backend/test_migrations.py tests/backend/test_migration_v2.py tests/backend/test_migration_v3.py tests/backend/test_migration_v4.py tests/backend/test_migration_v5.py tests/backend/test_migration_v6.py -q` and `.venv/bin/python -m unittest discover -s worker -p 'test_quality_schema.py' -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/migrations/versions/0007_yandex_matching.py worker/catalog_core.py tests/backend/test_migration_v7.py tests/backend/test_migrations.py tests/backend/test_migration_v2.py tests/backend/test_migration_v3.py tests/backend/test_migration_v4.py tests/backend/test_migration_v5.py tests/backend/test_migration_v6.py worker/test_quality_schema.py
git commit -m "feat: add yandex matching schema migration"
```

---

### Task 2: Matching core, decision rules and snapshot preservation

**Files:**
- Create: `worker/yandex_matching.py`
- Create: `worker/test_yandex_matching.py`
- Modify: `worker/yandex_favorites.py` (`_insert_favorite_item`, snapshot finalization copy)
- Modify: `worker/test_yandex_favorites.py`

**Interfaces:**
- Consumes migration 0007 `sync_item`, `yandex_track_matches`, `yandex_match_invalidations`, `review_queue`.
- Produces `match_favorites(db, *, connection_id: str = 'default', run_id: Optional[str] = None, now: Optional[str] = None) -> Dict[str, Any]` returning keys `run_id`, `connection_id`, `processed`, `present`, `missing`, `uncertain`, `reviews_created`, `reviews_updated`, `reviews_resolved`, `invalidated_skipped`.
- `match_favorites` selects latest succeeded favorites run unless `run_id` matches it; invalid/non-succeeded/non-favorites/historical/unknown target raises `ValueError`. It skips `source_unavailable`; active statuses it writes are `present`/`missing`/`uncertain_match`.
- Produces safe canonical `match_evidence_json` shape with `track`, `signals`, `candidates`, `selected`, `review_reason`; present items set links, high confidence and reason; uncertain items use low confidence and NULL links; missing items use `none`, `no_local_candidate` and NULL links.
- `match_favorites` updates `sync_item` matching fields and `updated_at`, upserts `yandex_track_matches` with status/result and increments `revision` only when stored decision content changes, and updates `sync_run` matched/missing/uncertain counters and `diff_json.counts` while leaving added/removed counts intact.
- `refresh_favorites` copies `match_confidence`, `match_reason_code`, `match_evidence_json`, `matched_at`, `match_invalidated_at` when preserving unchanged/renamed and removed rows.

- [ ] **Step 1: Write failing core tests**

In `worker/test_yandex_matching.py`, use temp `CatalogDB` and helpers that seed active local recordings/files/artists and succeeded favorites runs/items directly. Tests:
- `test_exact_metadata_duration_match_sets_present_evidence_and_counters`: unique active file matches title, artist, version and duration within 2000 ms; item/state become `present`, confidence `high`, reason `metadata_exact`, selected links and evidence are stored, run counters and `diff_json.counts` update, local file bytes and file/recording rows are unchanged, evidence contains no file path;
- `test_isrc_exact_unique_match_precedes_metadata_mismatch`: unique non-empty normalized ISRC match yields `isrc_exact`; ISRC conflict with different non-empty local ISRC yields `uncertain_match` reason `isrc_conflict`; no candidate yields `missing` reason `no_local_candidate` with confidence `none`;
- `test_plausible_candidate_with_missing_or_bad_duration_enters_review`: same title/overlapping artist with missing target/local duration gives `duration_unavailable` or `duration_mismatch`, `uncertain_match`, low confidence, NULL links;
- `test_remix_and_same_title_collisions_enter_review`: local original plus favorite remix is `uncertain_match` `version_conflict`; local original plus exact local remix matches remix; two compatible same-title candidates give `ambiguous_candidates`; overlapping artists/missing artist data enter review; test `test_same_title_disjoint_artist_does_not_block_unique_match` with an unrelated same-title disjoint-artist file and one unique exact match;
- `test_source_unavailable_rows_are_skipped`: existing `source_unavailable` item remains unchanged;
- `test_latest_run_and_validation`: non-favorites/non-succeeded/unknown run and invalid connection raise `ValueError`; latest succeeded run is selected;
- `test_snapshot_refresh_preserves_matching_fields`: a prior active item with match fields produces a new unchanged item and removed row with the same status/links/match fields; a new track starts without match fields.

- [ ] **Step 2: Run tests and verify RED**

Run: `.venv/bin/python -m unittest discover -s worker -p 'test_yandex_matching.py' -q`
Expected: FAIL importing `yandex_matching` and missing columns/behavior.

- [ ] **Step 3: Implement matching core and snapshot field preservation**

Create `worker/yandex_matching.py` with safe normalization helpers using `catalog_core.norm_text`, `classify_version`, and `duplicate_service.DuplicateConfig`; implement candidate loading, near-candidate boundary, version/artist/duration/ISRC rules, evidence builder, state upsert and counters. Each item's sync_item/state/review changes are committed atomically in one `BEGIN IMMEDIATE` transaction so a failure rolls back that item without changing local files. Modify `_insert_favorite_item` and finalization copy in `worker/yandex_favorites.py` for the new fields. Do not create review rows or invalidation APIs yet.

- [ ] **Step 4: Run focused and full worker tests GREEN**

Run: `.venv/bin/python -m unittest discover -s worker -p 'test_yandex_matching.py' -q` and `.venv/bin/python -m unittest discover -s worker -p 'test_*.py' -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add worker/yandex_matching.py worker/test_yandex_matching.py worker/yandex_favorites.py worker/test_yandex_favorites.py
git commit -m "feat: add yandex favorites matching core"
```

---

### Task 3: Stable Yandex identity, Chromaprint reference, removals and idempotence

**Files:**
- Modify: `worker/yandex_matching.py`
- Modify: `worker/test_yandex_matching.py`

**Interfaces:**
- Extends Task 2 `match_favorites` with stable state lookup by `(connection_id, track_id)`, recording-based link resolution, stored `reference_fingerprint`, removed reconciliation and strict idempotence.
- Confident match stores local active file `fingerprint` and `fingerprint_algorithm` on `yandex_track_matches.reference_fingerprint`/`fingerprint_algorithm`; only a unique version-compatible strong fingerprint match is `fingerprint_match` (`high`), conflict sends review.
- Non-invalidated stable link to a recording with active file is revalidated against current favorite version and reference fingerprint; valid link yields `yandex_id_match` and updates `file_id`; conflict yields `uncertain_match` reason `linked_candidate_conflict` and never auto-matches another recording; missing/inactive linked file falls through to normal matching.
- Removed favorites set `yandex_track_matches.status='removed'`; removed snapshot rows keep historical links/match fields. Repeated matching of same run/track changes no decision fields or revision.

- [ ] **Step 1: Write failing stable identity/idempotence tests**

Add tests:
- `test_stable_link_reused_across_snapshot` and `test_stable_link_follows_recording_active_file_replacement`: first metadata match stores state + reference fingerprint; new snapshot same track yields `yandex_id_match`; replacing the active file for the same recording updates `file_id` and remains present;
- `test_stable_link_conflict_does_not_fall_through`: disable/change version compatibility or replace active file with conflicting fingerprint while another recording would metadata-match; result is `uncertain_match` `linked_candidate_conflict`, second recording not auto-matched;
- `test_reference_fingerprint_matches_after_metadata_change`: stale linked file/recording removed, new recording with same synthetic Chromaprint and changed metadata matches `fingerprint_match`; unrelated fingerprint yields normal fallback; no reference records `fingerprint.available = False` in evidence; fingerprint match with version conflict enters review;
- `test_multiple_favorites_can_match_same_recording`: two favorite track IDs matching one active file both become `present` with same recording/file links;
- `test_removed_favorite_sets_state_removed_and_keeps_history`: new snapshot removes favorite; state becomes `removed`, removed item keeps historical match fields/links, active matching not run, later re-add can reuse valid state;
- `test_repeated_matching_is_idempotent`: two matching calls on same snapshot/clock return same counts and leave state revision/review fields/item rows unchanged; update with changed decision content increments revision once;
- `test_historical_snapshot_targets_are_rejected`: after a second succeeded run, explicit old `run_id` raises `ValueError` and old item/state remain unchanged.

- [ ] **Step 2: Run tests and verify RED**

Run: `.venv/bin/python -m unittest discover -s worker -p 'test_yandex_matching.py' -q`
Expected: FAIL missing stable link, fingerprint and removal behavior.

- [ ] **Step 3: Implement stable identity, fingerprint and removal reconciliation**

Extend `worker/yandex_matching.py` with recording-based stable link resolution, fingerprint comparison via `duplicate_service.compare_fingerprints` and `DuplicateConfig`, reference fingerprint storage, conflict fencing, removed reconciliation and decision-change revision logic. Keep all changes local to sync/match tables.

- [ ] **Step 4: Run tests GREEN**

Run: `.venv/bin/python -m unittest discover -s worker -p 'test_yandex_matching.py' -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add worker/yandex_matching.py worker/test_yandex_matching.py
git commit -m "feat: add stable yandex identity and fingerprint matching"
```

---

### Task 4: Review lifecycle and file review guards

**Files:**
- Modify: `worker/yandex_matching.py`
- Modify: `worker/test_yandex_matching.py`
- Modify: `backend/review_api.py`
- Modify: `worker/review_worker.py`
- Modify: `tests/backend/test_review_api.py`
- Modify: `worker/test_review_worker.py`

**Interfaces:**
- `match_favorites` creates/updates one active `review_queue` row with `review_kind='yandex_match'`, `reason='yandex_match_review'`, `status='pending'`, NULL file paths/sha256, safe details including reason/evidence, connection/track and latest `sync_item_id`, title/artist/album from the item.
- Repeated uncertain match updates the existing pending/queued review in place only when content changes; confident/missing/removed outcomes resolve pending reviews with `status='resolved'`, `resolved_at` and safe note. Summary counts `reviews_created`, `reviews_updated`, `reviews_resolved` reflect changes.
- Existing backend review actions and `review_worker.process_review_job` reject non-file review kinds with safe error code `review_kind_not_supported`, leaving review state and files untouched.

- [ ] **Step 1: Write failing review tests**

Add to `worker/test_yandex_matching.py`:
- `test_uncertain_match_creates_pending_safe_review`: remix/ambiguous case creates `review_kind='yandex_match'` row with NULL paths/sha256, safe details/evidence and no file changes; summary `reviews_created == 1`;
- `test_review_created_once_and_updated_in_place`: repeated same uncertain outcome reuses row id without revision bump; changed candidates/evidence updates same row, increments revision once and updates `sync_item_id`; different connection/track gets separate row; unique partial index blocks duplicate active review;
- `test_confident_or_removed_outcome_resolves_pending_review`: later confident match and removed favorite resolve pending review with timestamp/note; old resolved row stays as history; later uncertain creates a new pending row;
- `test_repeated_matching_is_idempotent` extended to review counts/rows.

Add to `tests/backend/test_review_api.py`:
- `test_review_api_rejects_yandex_match_kind`: list/detail remain readable, but approve/reject/requeue return safe 409 `review_kind_not_supported`, create no `review.apply` job and leave review unchanged.

Add to `worker/test_review_worker.py`:
- `test_review_worker_rejects_yandex_match_kind`: claimed `review.apply` job for a `yandex_match` review fails terminally with `review_kind_not_supported`, preserves review pending and does not touch quarantine/inbox files.

- [ ] **Step 2: Run tests and verify RED**

Run: `.venv/bin/python -m unittest discover -s worker -p 'test_yandex_matching.py' -q`, `.venv/bin/python -m unittest discover -s worker -p 'test_review_worker.py' -q` and `.venv/bin/python -m pytest tests/backend/test_review_api.py -q`
Expected: FAIL missing review creation/resolution and missing guards.

- [ ] **Step 3: Implement review lifecycle and guards**

Add review create/update/resolve logic to `worker/yandex_matching.py` using transactions and safe canonical details. Add `review_kind` guard in `backend/review_api.py` command path and `worker/review_worker.py` after loading review payload, with safe fixed messages and no path or token content.

- [ ] **Step 4: Run tests GREEN**

Run: `.venv/bin/python -m unittest discover -s worker -p 'test_yandex_matching.py' -q`, `.venv/bin/python -m unittest discover -s worker -p 'test_review_worker.py' -q` and `.venv/bin/python -m pytest tests/backend/test_review_api.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add worker/yandex_matching.py worker/test_yandex_matching.py backend/review_api.py worker/review_worker.py tests/backend/test_review_api.py worker/test_review_worker.py
git commit -m "feat: add yandex match review lifecycle and guards"
```

---

### Task 5: Manual invalidation and standalone CLI

**Files:**
- Modify: `worker/yandex_matching.py`
- Modify: `worker/test_yandex_matching.py`

**Interfaces:**
- Produces `invalidate_favorite_match(db, *, connection_id: str = 'default', track_id: Optional[str] = None, sync_item_id: Optional[int] = None, recording_id: Optional[int] = None, note: Optional[str] = None, now: Optional[str] = None) -> Dict[str, Any]` returning keys `connection_id`, `track_id`, `sync_item_id`, `rejected_recording_id`, `rejected_file_id`, `created_invalidation`, `status`, `match_reason_code`.
- Target must be on latest succeeded favorites snapshot and not removed; invalid/historical/no target/missing candidate raises safe `ValueError`. Candidate defaults to explicit `recording_id`, else item/state link. Inserts idempotent invalidation unique row, clears links/reference fingerprint when appropriate, sets invalidation timestamp and re-evaluates remaining candidates/review. If none remain, status `missing`, reason `manual_match_invalidated`; another confident candidate may become present; ambiguous remainder stays `uncertain_match`.
- Produces CLI `main(argv: Optional[List[str]] = None) -> int` in `worker/yandex_matching.py` with `match` and `invalidate` subcommands and options `--connection-id`, `--database-dir`, `--database-file`, `--track-id`, `--sync-item-id`, `--recording-id`, `--note`. `match` prints safe JSON summary; `invalidate` prints safe JSON result. Exit 0 success, 1 matching/database operation failure, 2 invalid configuration/arguments. No token needed; safe errors contain no traceback, token, raw body or host path.

- [ ] **Step 1: Write failing invalidation/CLI tests**

Add tests:
- `test_invalidate_match_clears_links_and_recomputes_remaining`: present item becomes missing/`manual_match_invalidated`; with another confident candidate it becomes present using that candidate; pending review updated/resolved appropriately;
- `test_invalidation_is_idempotent`: repeating same invalidation returns `created_invalidation=False`, no duplicate invalidation row, same final status; note update does not duplicate;
- `test_invalidation_persists_across_snapshots`: after new snapshot/re-add, rejected recording is skipped and old state/review remains consistent;
- `test_invalidation_does_not_affect_other_favorite`: two favorites matched to one file; invalidating one leaves the other present;
- `test_historical_targets_are_rejected`: old sync item and removed favorite targets raise `ValueError` for both `match_favorites` and `invalidate_favorite_match`;
- `test_cli_match_prints_safe_json`: `match --database-file ... --connection-id ...` prints matching summary and exit 0; invalid connection returns 2 with safe stderr; database/operation failure patched returns 1 without traceback/path/secret;
- `test_cli_invalidate_prints_safe_json`: `invalidate --connection-id ... --track-id ... --recording-id ... --note ... --database-file ...` returns 0 and JSON result, invalid/missing target returns 2 safe error; token/secret never present;
- environment/path defaults tested via `MUSIC_DATABASE_FILE` or `MUSIC_DATABASE_DIR` with temporary files.

- [ ] **Step 2: Run tests and verify RED**

Run: `.venv/bin/python -m unittest discover -s worker -p 'test_yandex_matching.py' -q`
Expected: FAIL missing `invalidate_favorite_match` and CLI `main`.

- [ ] **Step 3: Implement invalidation and CLI**

Add invalidation lookup/insert/re-evaluation to `worker/yandex_matching.py` reusing matching helpers and transactions. Add argparse subcommands, database path resolution matching #16 conventions, safe fixed error formatting with no traceback and no raw `ValueError`/SQLite messages containing paths. Ensure invalidation updates review/state and never touches local files.

- [ ] **Step 4: Run focused and full worker tests GREEN**

Run: `.venv/bin/python -m unittest discover -s worker -p 'test_yandex_matching.py' -q` and `.venv/bin/python -m unittest discover -s worker -p 'test_*.py' -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add worker/yandex_matching.py worker/test_yandex_matching.py
git commit -m "feat: add yandex match invalidation and CLI"
```

---

### Task 6: Documentation and full verification

**Files:**
- Create: `docs/yandex-favorites-matching.md`
- Modify: `docs/yandex-favorites.md`, `docs/architecture.md`, `docs/current-state.md`, `docs/deployment.md`, `README.md`, `worker/README.md`

**Interfaces:**
- Documentation covers migration `0007_yandex_matching`, worker schema v8, matching signals/precedence, safe evidence fields, review kind and guards, manual invalidation, CLI usage, snapshot preservation, multiple-favorites reuse and explicit non-goals.

- [ ] **Step 1: Update documentation**

Create `docs/yandex-favorites-matching.md`; update docs references, current state, architecture data flow, deployment migration note, README doc list and worker README. State explicitly that acquisition (#18), API/job scheduler (#19), web UI (#25) and manual review confirmation UI/API are not implemented yet. English, no em/en dashes, no secrets or runtime data.

- [ ] **Step 2: Run full verification**

Run:
```bash
.venv/bin/python -m ruff check .
.venv/bin/python -m pytest -q
.venv/bin/python -m unittest discover -s worker -p 'test_*.py' -q
git diff --check
```
Expected: ruff clean, all pytest pass, worker tests OK, diff check clean.

- [ ] **Step 3: Commit**

```bash
git add docs/yandex-favorites-matching.md docs/yandex-favorites.md docs/architecture.md docs/current-state.md docs/deployment.md README.md worker/README.md
git commit -m "docs: document yandex favorites matching engine"
```
