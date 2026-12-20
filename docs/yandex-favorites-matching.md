# Yandex Music Favorites Matching and Review

`worker/yandex_matching.py` matches active Yandex Music favorites from a succeeded snapshot to active local recordings and files. It persists confidence and safe evidence, routes uncertain or conflicting cases to review, keeps repeated matching idempotent and supports manual invalidation. It builds on the snapshot engine in [yandex-favorites.md](yandex-favorites.md) and the shared client in [yandex-music-client.md](yandex-music-client.md).

Matching never deletes, moves, retags or rewrites local audio files, `files` rows or `recordings` rows. The local catalog remains the source of truth for local files; Yandex Music favorites remain the source of user intent.

## Scope

Implemented in issue #17:

- matching active favorites to active local recordings/files;
- stable Yandex track identity, ISRC, metadata, duration, version protection and stored Chromaprint references;
- persisted confidence, reason codes and safe evidence;
- synchronization reviews in `review_queue` with `review_kind = 'yandex_match'`;
- idempotent repeated matching and manual invalidation;
- migration `0007_yandex_matching` and worker schema version 8;
- standalone `match` and `invalidate` CLI commands.

Not implemented yet:

- authorized missing-track acquisition or `source.fetch` jobs (#18);
- HTTP sync endpoints, persisted job handlers and scheduler controls (#19);
- web synchronization screens and manual review confirmation UI/API (#25).

## Data Model

Migration `0007_yandex_matching` revises `0006_favorites_snapshot`. Worker `CatalogDB` schema version is 8. Back up the catalog database before applying the migration. Downgrade drops only objects added by 0007 and preserves sync, review and catalog rows.

### `sync_item` match fields

- `match_confidence`: `high`, `low` or `none`;
- `match_reason_code`: machine-readable outcome such as `metadata_exact`, `isrc_exact`, `fingerprint_match`, `yandex_id_match`, `version_conflict`, `isrc_conflict`, `linked_candidate_conflict`, `ambiguous_candidates`, `manual_match_invalidated` or `no_local_candidate`;
- `match_evidence_json`: canonical safe JSON evidence;
- `matched_at`: timestamp of the current high-confidence match;
- `match_invalidated_at`: latest manual invalidation timestamp.

Present matches store `recording_id` and `file_id`. Missing, uncertain and invalidated items store `NULL` in both columns. Snapshot refresh copies match fields alongside status, metadata and links for unchanged, renamed and removed rows; new and re-added active rows start without a match and are processed by `match_favorites`.

### Stable per-track state

`yandex_track_matches` stores one row per `(connection_id, track_id)` with the latest status (`present`, `missing`, `uncertain_match` or `removed`), current outcome links, stable link identity, confidence, reason code, evidence, metadata hash, revision, last run ID and timestamps.

`stable_recording_id` and `stable_file_id` preserve the non-invalidated stable Yandex link separately from outcome links. They survive uncertain/conflict outcomes, follow an active file replacement for the same recording, and are cleared on manual invalidation of that source recording. `recording_id` and `file_id` remain the current accepted outcome links and are NULL for uncertain, missing and removed outcomes.

`candidate_pool_hash` records the active local candidate pool and matching thresholds used for the latest outcome. Repeated matching on the same snapshot is a no-op only when the favorite item metadata and this candidate pool are unchanged, so local library changes still trigger re-evaluation on the same snapshot.

A confident match stores the matched local active file fingerprint and algorithm in `reference_fingerprint` and `fingerprint_algorithm`. This reference is not a fingerprint from Yandex. It is a local Chromaprint captured from a previously confident match for the same stable Yandex track, so later matching can recover when tags or the active file change.

`yandex_match_invalidations` is append-only rejection history keyed uniquely by `(connection_id, track_id, recording_id)` with optional `file_id`, note and creation time. Matching skips invalidated recordings for that track only.

### Review queue extension

`review_queue` adds:

- `review_kind`: `file` (default for existing rows) or `yandex_match`;
- `sync_item_id`, `connection_id` and `track_id`.

A partial unique index `uq_review_queue_active_yandex_match` allows one active `pending` or `queued` synchronization review per connection and track. Synchronization reviews store NULL file paths and SHA256 and never represent physical files.

## Matching Rules

Only the latest succeeded favorites run for the connection is mutable. Historical succeeded runs and their rows stay unchanged; explicit historical targets raise `ValueError`. Active favorite items are evaluated; `source_unavailable` rows are skipped and `removed_from_favorites` rows reconcile stable state to `removed`, resolving pending reviews.

Local candidates are active files only. A recording or active file is never modified. Multiple favorites may independently point to the same local recording/file; no copy is created. Invalidation is scoped to one connection, track ID and recording, so invalidating one favorite does not affect another favorite sharing that file.

### Candidate boundary

A local recording enters the candidate pool through a non-invalidated stable Yandex link, matching ISRC, stored reference Chromaprint comparison, or normalized title/base-title equality with overlapping artist evidence or missing artist metadata. A same-title recording with a completely disjoint artist set is unrelated and does not block a unique exact match.

### Signals and precedence

1. **Stable Yandex ID**: a non-invalidated state link identifies a recording, not a permanent file. Matching resolves that recording's current active file, checks version compatibility and compares a stored reference fingerprint when available. A valid link yields `present`, confidence `high`, reason `yandex_id_match`. A conflict yields `uncertain_match` with `linked_candidate_conflict` and does not silently fall through to another recording. A stale link with no active file is ignored.
2. **Chromaprint**: when a stored reference fingerprint exists, matching compares it with active file fingerprints using the duplicate service thresholds. A unique strong match with compatible version yields `fingerprint_match`; a version conflict enters review as `version_conflict`.
3. **ISRC**: normalized exact non-empty ISRC on one compatible active candidate yields `isrc_exact`. Different non-empty ISRC values conflict and enter review as `isrc_conflict`.
4. **Metadata and duration**: normalized base-title/version compatibility, normalized artist equality, duration difference within 2000 ms and no ISRC conflict yield `metadata_exact`. Missing duration, duration mismatch or ambiguous candidates enter review.
5. **Version protection**: `classify_version` and stored version type/flags/base title are used. Remix, acoustic, live, remaster, instrumental, radio edit, extended, slowed, sped-up and other versions never auto-match each other. Multiple strong candidates or conflicting signals enter review; no candidate yields `missing` with `no_local_candidate`.

Evidence is canonical safe JSON with `track`, `signals`, `candidates`, `selected` and `review_reason`. It contains IDs, normalized metadata, duration deltas, signal results, fingerprint similarity/coverage and rejection reasons only. It never contains tokens, secrets, raw Yandex response bodies or local file paths.

## Review Lifecycle

An uncertain result creates or updates one active `review_queue` row:

- `review_kind = 'yandex_match'`;
- `reason = 'yandex_match_review'`;
- `status = 'pending'` for a new row;
- `sync_item_id` points to the latest evaluated snapshot item;
- title, artist and album come from the favorite item;
- paths and SHA256 are NULL;
- safe details contain connection, track, reason code, confidence and evidence.

Repeating the same uncertain outcome reuses the same row without a revision bump. Changed evidence, candidates or snapshot item updates that row in place and increments revision once. A later high-confidence, missing or removed outcome resolves pending synchronization reviews with `resolved_at` and a safe note; old resolved rows remain history. Queued or already resolved/rejected/failed reviews are not overwritten.

Existing file review endpoints still list and show rows, but approve/reject/requeue return HTTP 409 `review_kind_not_supported` for non-file review kinds. `review_worker.process_review_job` fails such jobs terminally with `review_kind_not_supported` without changing the review, reading files or moving files.

## Manual Invalidation and CLI

`invalidate_favorite_match` works only on an active item of the latest succeeded favorites snapshot. It defaults the rejected recording to the item or stable state link, or accepts an explicit recording ID, writes an idempotent invalidation row, clears rejected links and reference fingerprint when derived from the rejected candidate, then re-evaluates remaining candidates. If none remain, status is `missing` with reason `manual_match_invalidated`; another confident candidate may become `present`; an ambiguous remainder stays `uncertain_match`. Reviews are updated or resolved consistently. Historical targets and removed favorite rows raise `ValueError`.

CLI commands:

```sh
python3 worker/yandex_matching.py match \
  --database-file /music/database/catalog.sqlite3 \
  --connection-id default

python3 worker/yandex_matching.py invalidate \
  --database-file /music/database/catalog.sqlite3 \
  --connection-id default \
  --track-id 101:201 \
  --recording-id 1 \
  --note "wrong local copy"
```

Shared options: `--connection-id`, `--database-dir`, `--database-file`. `invalidate` also accepts `--track-id`, `--sync-item-id`, `--recording-id` and `--note`. Connection defaults to `YANDEX_FAVORITES_CONNECTION_ID` or `default`. Database path uses `--database-file`, then `MUSIC_DATABASE_FILE`, then `MUSIC_DATABASE_DIR/catalog.sqlite3` with default `/music/database`. No token is needed; matching is local and deterministic.

Both commands print safe JSON and return 0 on success, 1 on matching/database operation failure and 2 on invalid arguments or target configuration. Errors contain no traceback, token, raw response body or host path.

A successful invocation does not implement automatic acquisition, scheduling, HTTP APIs or web review confirmation. Those remain future work in #18, #19 and #25.

## Verification

```sh
.venv/bin/python -m unittest discover -s worker -p 'test_yandex_matching.py' -q
.venv/bin/python -m pytest tests/backend/test_review_api.py -q
.venv/bin/python -m unittest discover -s worker -p 'test_*.py' -q
.venv/bin/python -m ruff check .
git diff --check
```

`worker/test_yandex_matching.py` uses temporary databases and synthetic metadata/fingerprints. No network calls or real tokens are used.
