# Yandex Favorites Matching and Review Design

## Status

Draft for approval before implementation planning. Issue #17.

## Intent

Match each active favorite in the Yandex Music favorites snapshot from issue #16 to at most one active local recording/file in the catalog, without silently merging versions. Persist a confidence level and safe evidence, send ambiguous or conflicting cases to review, keep repeated matching idempotent, and allow a user to invalidate a match manually.

The local catalog remains the source of truth for local files. Matching never deletes, moves, retags or rewrites audio files, catalog recordings or files. Yandex Music favorites are the source of user intent.

Issue #17 acceptance:

- Matching uses stable Yandex IDs, ISRC, metadata, duration and Chromaprint where available.
- Confidence and evidence are persisted.
- Low-confidence or conflicting versions enter review.
- Matches are idempotent and can be invalidated manually.
- Tests cover remix and same-title collisions.

## Goals

- Match active items of a succeeded favorites snapshot to active local recordings/files.
- Persist match outcome, confidence, reason code and safe evidence per snapshot item and in a stable per-track state.
- Reuse stable Yandex track IDs across snapshots and re-runs while still enforcing version protection.
- Send ambiguous, conflicting or under-specified candidates to the existing review queue with a distinct review kind.
- Keep matching idempotent: repeating it creates no duplicate state rows, review rows or links.
- Provide a manual invalidation path that survives future snapshot refreshes and does not silently rematch the rejected candidate.
- Use Chromaprint only when a reference fingerprint is genuinely available for the Yandex track; never invent one.
- Keep the engine reusable by #18 acquisition, #19 scheduler/API/history and #25 sync UI.

## Non-goals

- Downloading or acquiring missing tracks, source links and `source.fetch` jobs (#18).
- Scheduler, HTTP API endpoints, job handlers, retries and history screens (#19).
- Web UI screens (#25).
- Automatic metadata correction, tag writing, file moves or imports.
- Automatic merging of remixes, live versions, remasters, acoustics, instrumentals, radio edits, extended versions, slowed/sped-up versions or other variants.
- Fetching audio or computing remote Chromaprint from Yandex Music during matching.
- Changing the playlist monitor, Yandex client contract or favorites snapshot diff rules from #16, except preserving the new matching fields in new snapshots.

## Constraints

- Python standard library and existing worker modules only; no new runtime dependency.
- Use SQLite WAL, Alembic migration `0007_yandex_matching` revising `0006_favorites_snapshot`, and worker schema version 8.
- A favorites item belongs to one `connection_id`; default is `default`. Playlist rows with `playlist_uuid` set are excluded.
- Active favorite candidates are local files with `files.status = 'active'`; inactive, replaced or purged files are never candidates.
- A matched item stores one `recording_id` and one `file_id`; an uncertain or missing item stores NULL links.
- One active file per recording already exists in schema v2. Matching must respect it.
- Evidence must contain no tokens, secrets, raw Yandex response bodies or host filesystem paths. IDs, safe metadata, signals, scores and timestamps are allowed.
- No em/en dashes in repository files; English docs, code and commits; Russian chat.
- Tests use temporary SQLite databases, synthetic metadata and fingerprints, and fake data only; no network or real tokens.

## Selected Approach

The chosen approach extends the per-snapshot `sync_item` row with match fields, adds a stable per-track state table keyed by `connection_id + track_id`, and extends `review_queue` with a review kind and synchronization references.

Reasons:

- Per-snapshot fields keep historical runs meaningful and expose confidence/evidence to later API/UI tasks.
- The stable state table carries identity, idempotence, stored reference fingerprints and manual invalidations across snapshot runs.
- Invalidations must not disappear when a favorite is removed and re-added or when a new snapshot run is created.
- Extending `review_queue` keeps the documented single review model while explicit separation from file review avoids corrupting existing file review actions.

### Approaches considered

1. Selected: match fields in `sync_item`, stable `yandex_track_matches` state, invalidations table, and `review_queue` extended with `review_kind='yandex_match'`.
2. Rejected: separate synchronization review table only. This isolates file review, but diverges from the documented review queue and forces later UI/API work to merge two review lists.
3. Rejected: only new columns on `sync_item`, with no stable state. This is smaller, but manual invalidation and stored Chromaprint evidence are lost when a track disappears and returns or when history baseline rows change.

## Data Model and Migration

Migration `0007_yandex_matching` revises `0006_favorites_snapshot`. Downgrade drops only objects added by this revision and preserves existing sync, review and catalog rows.

### `sync_item` additions

- `match_confidence TEXT`: `high`, `low` or `none`; NULL means not yet processed. Removed snapshot rows copy prior match fields rather than clearing them.
- `match_reason_code TEXT`: short machine-readable reason such as `metadata_exact`, `isrc_exact`, `fingerprint_match`, `yandex_id_match`, `ambiguous_candidates`, `version_conflict`, `duration_mismatch`, `isrc_conflict`, `insufficient_metadata`, `no_local_candidate` or `manual_match_invalidated`.
- `match_evidence_json TEXT NOT NULL DEFAULT '{}'`: safe JSON evidence.
- `matched_at TEXT`: timestamp of the current confident decision, NULL for missing/uncertain/invalidated.
- `match_invalidated_at TEXT`: latest manual invalidation timestamp for the current outcome, if any.

Add an index on `sync_item(status, match_confidence)` for review and UI queries.

### `yandex_track_matches` state

One row per `(connection_id, track_id)`:

- `id INTEGER PRIMARY KEY`;
- `connection_id TEXT NOT NULL DEFAULT 'default'`;
- `track_id TEXT NOT NULL`;
- `status TEXT`: latest outcome `present`, `missing`, `uncertain_match` (or removed when no longer active);
- `recording_id INTEGER REFERENCES recordings(id) ON DELETE SET NULL`;
- `file_id INTEGER REFERENCES files(id) ON DELETE SET NULL`;
- `match_confidence TEXT`;
- `match_reason_code TEXT`;
- `match_evidence_json TEXT NOT NULL DEFAULT '{}'`;
- `metadata_hash TEXT`: metadata hash from the last processed snapshot item;
- `reference_fingerprint BLOB` and `fingerprint_algorithm INTEGER`: Chromaprint reference of the local file previously matched to this stable Yandex track, when available;
- `last_run_id TEXT REFERENCES sync_run(id) ON DELETE SET NULL`;
- `revision INTEGER NOT NULL DEFAULT 1`;
- `created_at TEXT NOT NULL`, `updated_at TEXT NOT NULL`;
- `UNIQUE(connection_id, track_id)`.

The reference fingerprint is not a fingerprint provided by Yandex. It is recorded from a local file only after a confident match to this stable Yandex track. It can then help later matching when the same local audio has changed location or tags. Invalidation of a matched candidate clears the reference fingerprint when that candidate was its source.

### `yandex_match_invalidations`

Append-only rejection history, so repeated manual invalidations survive rematches:

- `id INTEGER PRIMARY KEY`;
- `connection_id TEXT NOT NULL DEFAULT 'default'`;
- `track_id TEXT NOT NULL`;
- `recording_id INTEGER NOT NULL REFERENCES recordings(id) ON DELETE CASCADE`;
- `file_id INTEGER REFERENCES files(id) ON DELETE SET NULL`;
- `note TEXT`;
- `created_at TEXT NOT NULL`;
- `UNIQUE(connection_id, track_id, recording_id)`.

Matching skips any candidate recording present in this table for the same connection and track ID.

### `review_queue` additions

- `review_kind TEXT NOT NULL DEFAULT 'file' CHECK (review_kind IN ('file', 'yandex_match'))`;
- `sync_item_id INTEGER REFERENCES sync_item(id) ON DELETE SET NULL`;
- `connection_id TEXT`;
- `track_id TEXT`.

Add a partial unique index for one active synchronization review per connection and track:

`uq_review_queue_active_yandex_match` on `review_queue(connection_id, track_id)` where `review_kind = 'yandex_match'` and `status IN ('pending', 'queued')`.

Existing file review rows keep `review_kind = 'file'` and NULL synchronization fields. File review endpoints and workers must refuse to apply file actions to a `yandex_match` row safely. Synchronization review actions are future work in #25 and API work in #19; #17 only creates, updates and resolves review records.

## Matching Module and Interfaces

New module `worker/yandex_matching.py`.

### `match_favorites`

`match_favorites(db, *, connection_id='default', run_id=None, now=None) -> dict`

- Validates `connection_id` with the same safe pattern as #16.
- Selects `run_id` when provided; otherwise selects the latest succeeded favorites run for the connection (`playlist_uuid IS NULL`, ordered by `finished_at DESC, id DESC`). Only the latest succeeded run may be matched or mutated. A non-favorites, non-succeeded, historical or unknown run raises `ValueError`; older snapshots remain immutable history.
- Processes active favorite items of that run. `removed_from_favorites` rows are skipped for candidate matching, but `match_favorites` is the owner that reconciles their stable state and pending reviews: it sets `yandex_track_matches.status = 'removed'`, resolves pending `yandex_match` reviews with a safe note that the favorite is no longer active, and leaves the removed snapshot row's prior metadata, links and match fields as historical record. Existing `source_unavailable` rows are left unchanged because source availability belongs to #18.
- Runs in bounded SQLite transactions; does not hold a write transaction while evaluating candidates.
- Updates matching fields and links on `sync_item`, updates `yandex_track_matches`, creates/updates/resolves `review_queue` rows, and updates `sync_run.matched_count`, `missing_count`, `uncertain_count` plus the matching keys inside `diff_json.counts`.
- Returns a safe summary: `run_id`, `connection_id`, counts of processed, present, missing, uncertain, reviews created/updated/resolved and invalidated candidates skipped. No secrets or paths.

### `invalidate_favorite_match`

`invalidate_favorite_match(db, *, connection_id='default', track_id=None, sync_item_id=None, recording_id=None, note=None, now=None) -> dict`

- Resolves the target item only on the latest succeeded favorites snapshot for the connection: by explicit `sync_item_id` when it belongs to that snapshot and is not removed, or by `connection_id` plus `track_id`. Historical snapshot items raise `ValueError` instead of being mutated.
- Determines the candidate recording to reject from explicit `recording_id`, the item's current link or the latest state link. Raises `ValueError` if no target or candidate can be determined. At least one valid identifier is required.
- Inserts an idempotent row in `yandex_match_invalidations` (repeating the same invalidation does not create another row).
- Clears current links, records `match_confidence='none'`, reason `manual_match_invalidated`, and invalidation timestamp; clears a reference fingerprint derived from the rejected candidate.
- Re-evaluates the item excluding invalidated candidates. The final status is `present` only if another candidate is confidently matched, `uncertain_match` if other candidates are ambiguous/conflicting, or `missing` if none remain.
- Closes a pending `yandex_match` review when the outcome no longer needs review, or creates/updates one if the remaining candidates still need review.
- Returns a safe summary containing the sync item ID, connection/track IDs, rejected recording/file IDs and final status. Does not modify local files.

### `match_favorites` CLI

Provide a small standalone CLI in `worker/yandex_matching.py` for manual operation before #19 API:

- `match`: run `match_favorites` on the latest snapshot and print the safe JSON summary; exit 0 on success, 1 on matching failure, 2 on invalid configuration.
- `invalidate`: require `--track-id` or `--sync-item-id`, optional `--connection-id`, `--recording-id`, `--note`, `--database-dir`, `--database-file`; print the safe JSON result with the same exit-code rules.
- Reuse #16 database path and connection ID conventions. No token is needed because matching is local and deterministic.

## Matching Rules

The algorithm is conservative. A wrong automatic merge of versions is worse than sending a case to review.

### Candidate and signal collection

For each active favorite item:

1. Read target metadata: canonical `track_id`, normalized title and artists, recorded version classification, `duration_ms`, `isrc`, `album`, `album_id`, `metadata_hash`.
2. Load active local files joined to recordings, recording artists, releases where present, normalized ISRC, local duration in milliseconds and local Chromaprint.
3. Exclude recordings invalidated for this connection and track ID.
4. Plausible candidate boundary: a local active recording enters the candidate pool only through one of these signals:
   - a non-invalidated stable Yandex ID link;
   - matching normalized ISRC;
   - a Chromaprint match or conflict against an available stored reference fingerprint;
   - normalized title or base-title equality with overlapping artist evidence (same primary artist or partial artist-set overlap) or missing target artist metadata.
   A same-title recording with a completely disjoint artist set is unrelated, not a collision and not a plausible candidate. A same-title recording with matching or overlapping artists, missing artist metadata, conflicting version classification or duration disagreement is plausible and can require review. Unrelated same-title files therefore do not block a unique exact match.
5. Evaluate these signals:
   - **Stable Yandex ID**: a non-invalidated `yandex_track_matches` link identifies a recording, not a permanent physical file. Resolve that recording's current active file. Require that the current favorite's version classification does not conflict with the linked recording's version, and that a stored reference fingerprint does not conflict with the current active file when both are available. Quality replacement of an active file for the same recording keeps the link when those checks pass, and updates the stored `file_id`.
   - **Chromaprint**: when `reference_fingerprint` exists for this connection and track ID, compare it with candidate active file fingerprints using the existing `duplicate_service.compare_fingerprints` and `DuplicateConfig`. A strong match requires at least `duplicate_similarity` and `duplicate_coverage` and version compatibility. A confident fingerprint signal with a version conflict goes to review.
   - **ISRC**: normalized non-empty target ISRC equal to normalized local recording ISRC. A single compatible candidate is strong; multiple matches, conflicting version classification or a significant duration disagreement go to review. A candidate with a different non-empty ISRC is treated as an ISRC conflict for metadata auto-matching.
   - **Metadata and duration**: normalized title equality or matching normalized base title plus compatible version type/flags, normalized artist set equality, and duration difference at most 2000 ms. Album equality is recorded as supporting evidence, not required for auto-match. Missing target or local duration prevents automatic metadata matching and goes to review when a plausible candidate exists.
   - **Version protection**: use `classify_version` and stored `recordings.version_type`, `version_flags`, `base_title` and `version_key`. Remix, acoustic, live, remaster, instrumental, radio edit, extended, slowed, sped-up and other different versions never auto-match each other.

### Decision precedence

1. If a valid, non-invalidated stable Yandex ID link exists and the linked recording still has an active file, the link has priority. If version validation and fingerprint conflict checks pass, use it with confidence `high`, reason `yandex_id_match`. It disambiguates metadata-only duplicates because the Yandex ID is the stable identity.
2. If that non-invalidated stable link's active recording conflicts on version or reference fingerprint, do not fall through and silently auto-match another recording. Set `uncertain_match` with reason `linked_candidate_conflict` (or the specific conflict reason) and create/update review. A stale link whose recording or active file no longer exists is ignored and normal matching may proceed.
3. Otherwise, if a unique compatible strong Chromaprint match exists, use it with reason `fingerprint_match`.
4. Otherwise, if a unique compatible ISRC match exists, use it with reason `isrc_exact`.
5. Otherwise, if a unique metadata-and-duration match exists and no conflicting strong signal points to another recording, use it with reason `metadata_exact`.
6. If strong signals point to more than one recording, or two or more active candidates remain equally plausible, set `uncertain_match` with reason `ambiguous_candidates` or `conflicting_signals` and create/update review.
7. If at least one plausible candidate exists but version, ISRC, duration, metadata completeness or fingerprint checks conflict or are missing, set `uncertain_match` with the most specific reason such as `version_conflict`, `isrc_conflict`, `duration_mismatch`, `duration_unavailable`, `fingerprint_conflict`, `linked_candidate_conflict` or `insufficient_metadata` and create/update review.
8. If there is no plausible local candidate at all, set `missing` with confidence `none` and reason `no_local_candidate`.
9. No automatic match is allowed on a low-confidence or conflicting result. Uncertain items have NULL `recording_id` and `file_id`.
10. Matching uniqueness is per favorite item, not a global reservation of local files. More than one favorite may reference the same active recording/file when each favorite independently satisfies the matching rules; only one local file is kept and no copy is created. Invalidation is keyed by connection, track ID and recording, so invalidating one favorite does not invalidate another favorite's match to the same recording.

### Evidence format

`match_evidence_json` is canonical JSON with a stable shape:

- `track`: safe target identifiers and metadata hash, version/type/flags, duration, ISRC, album ID/album and availability;
- `signals`: booleans/values for `yandex_id`, `isrc`, `metadata` comparisons, `duration_delta_ms`, `version_compatible` and `fingerprint` (`available`, `similarity`, `coverage`, `offset_frames`, `algorithm`);
- `candidates`: safe candidate summaries with `recording_id`, `file_id`, safe title/artists/album/version fields, local duration, ISRC, `duration_delta_ms`, `blocked_by_invalidation` and rejection/selection reasons;
- `selected`: `recording_id` and `file_id` for present items, otherwise NULL;
- `review_reason`: reason code or NULL.

Evidence never includes local file paths, tokens, raw Yandex payloads or exception bodies.

## Snapshot Preservation and Counters

`refresh_favorites` from #16 must copy the new per-item match fields (`match_confidence`, `match_reason_code`, `match_evidence_json`, `matched_at`, `match_invalidated_at`) alongside status and links when creating unchanged/renamed or removed rows for a new snapshot. New or re-added items start without a match and are processed by `match_favorites`.

Matching updates `sync_item.updated_at` to the match timestamp and updates `sync_run` matching counters. `added_count` and `removed_count` are not changed. `diff_json.counts.matched`, `missing`, `uncertain` and `active` reflect the post-match snapshot. Historical succeeded runs and their items are not modified by later runs.

## Review Lifecycle

- Uncertain outcome: insert a `review_queue` row with `review_kind='yandex_match'`, reason `yandex_match_review` (details contain the safe reason code and evidence), title/artist/album from the item, NULL file paths and SHA256, status `pending`. If an active pending/queued review exists for the connection and track, update its item reference, metadata, details and increment `revision` only when content changes.
- Confident or missing outcome: any active `pending` matching review for the same connection and track becomes `resolved` with safe note and `resolved_at`. Do not overwrite `queued` or already resolved/rejected/failed review states.
- Removed favorite: resolve pending matching reviews with a safe note that the favorite is no longer active.
- Review rows store no files. Existing file review actions in the API and review worker must reject `review_kind != 'file'` with a safe error and must not attempt file moves.
- Future #25 may add match review actions; #17 does not implement manual confirmation through the review API, only the invalidation function and CLI.

## Idempotence and Concurrency

- Matching uses conditional updates inside `BEGIN IMMEDIATE` for state, item and review changes; repeated calls with the same snapshot and inputs produce the same statuses, links, confidence, reasons, evidence and review row IDs.
- Revisions increment only when stored decision content changes. `updated_at` and `last_run_id` may still reflect the latest matching call.
- A partial unique index guarantees one active synchronization review per connection/track.
- Invalidations are unique by connection, track and recording.
- Concurrent matching on the same connection should be safe through conditional writes and transactions; #19 adds scheduler-level job exclusivity. #17 tests deterministic repeated runs and concurrent duplicate prevention where SQLite constraints apply.

## Error Handling and Safety

- Invalid identifiers, missing/non-succeeded runs and missing targets raise safe `ValueError` messages without secrets or paths.
- Matching failures do not mutate audio files or catalog recordings/files. State/item/review changes for one item are written atomically so a partial item result is not visible as succeeded.
- CLI catches expected errors and prints only safe messages; no tracebacks, tokens, raw payloads or host paths.
- Chromaprint similarity is evidence only; it never triggers deletion, replacement or moving of files.

## Tests and Verification

`worker/test_yandex_matching.py` using temporary `CatalogDB` databases and synthetic records/fingerprints:

- exact metadata and duration match becomes `present` with high confidence and persisted evidence;
- stable Yandex ID link is reused idempotently and survives a new snapshot; a link tied to a recording follows its replacement active file while validation passes; when the non-invalidated linked candidate conflicts on version or fingerprint, matching enters review and does not silently fall through to another version;
- remix favorite against local original goes to `uncertain_match` and review, never `present`; matching remix to an exact local remix succeeds;
- same-title collisions with overlapping artists, missing artist data or multiple compatible candidates enter review without links; a same-title recording with a completely disjoint artist set is ignored and does not block a unique exact match;
- several favorites may independently match the same active recording/file, and invalidating one favorite does not invalidate another favorite's match;
- ISRC exact match, ISRC conflict, ambiguous ISRC candidates, missing duration and duration mismatch paths;
- stored Chromaprint reference allows a fingerprint match where metadata changed; fingerprint version conflict goes to review; no reference records fingerprint as unavailable;
- low-confidence reviews are created once, updated in place, and resolved when a later match is confident or removed; removed favorites set stable state to `removed`, resolve pending reviews and preserve historical match fields on removed snapshot rows;
- manual invalidation clears links, blocks silent rematch of that recording across runs, recomputes other candidates and is idempotent;
- repeated matching creates no duplicate state, invalidation or review rows; run counters and `diff_json.counts` update; historical succeeded runs stay unchanged and explicit historical targets are rejected;
- local file bytes, file rows, recording rows and paths remain unchanged;
- review API/worker rejects file actions on `yandex_match` rows safely;
- CLI `match` and `invalidate` produce safe JSON and exit codes; migration `0007_yandex_matching` fresh/upgrade/downgrade and worker schema v8 tests.

Full verification follows the project standard: `ruff check .`, `pytest -q`, worker unittest discovery, and `git diff --check`.

## Documentation

Create `docs/yandex-favorites-matching.md` and update `docs/yandex-favorites.md`, `docs/architecture.md`, `docs/current-state.md`, `docs/deployment.md`, `README.md` and `worker/README.md` with the matching rules, migration `0007`, schema version 8, confidence/evidence fields, review behavior, invalidation and explicit non-goals. State clearly that acquisition (#18), API/job scheduler (#19) and UI (#25) remain future work.

## Builder Decisions Left Open

- Exact helper names inside `worker/yandex_matching.py`.
- Exact SQL index names beyond the named critical indexes.
- Exact safe summary wording for CLI and matching result keys beyond the behavior above.
- Whether to factor shared query helpers with `worker/yandex_favorites.py` without changing its public behavior.
