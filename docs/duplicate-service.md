# Duplicate detection service

`worker/duplicate_service.py` centralizes exact SHA256 and Chromaprint duplicate detection for imports and recomputation.

## Threshold configuration

`DuplicateConfig` has defaults matching the previous worker behavior and can be overridden with environment variables:

| Variable | Default | Purpose |
| --- | --- | --- |
| `MUSIC_DUPLICATE_MAX_OFFSET` | `160` | Maximum fingerprint frame offset searched |
| `MUSIC_DUPLICATE_COARSE_STEP` | `4` | Fine refinement radius around the best coarse offset |
| `MUSIC_DUPLICATE_MIN_LENGTH_RATIO` | `0.64` | Minimum shorter/longer fingerprint length ratio |
| `MUSIC_DUPLICATE_COARSE_SIMILARITY` | `0.72` | Minimum coarse-stage similarity |
| `MUSIC_DUPLICATE_MIN_OVERLAP_RATIO` | `0.65` | Minimum overlap ratio against the shorter fingerprint |
| `MUSIC_DUPLICATE_MIN_OVERLAP_FRAMES` | `100` | Minimum overlap length in frames |
| `MUSIC_DUPLICATE_COVERAGE_PENALTY` | `0.075` | Penalty for lower coverage in final score |
| `MUSIC_DUPLICATE_SIMILAR_AUDIO_SIMILARITY` | `0.80` | Minimum similarity to consider a candidate |
| `MUSIC_DUPLICATE_SIMILARITY` | `0.90` | High similarity threshold for duplicate/different-version policies |
| `MUSIC_DUPLICATE_COVERAGE` | `0.95` | High coverage threshold for duplicate/different-version policies |

Invalid values fail with `ValueError` before processing. `compare_fingerprints` searches every offset in `[-max_offset, max_offset]` at coarse stage so small shifts are not missed, then refines with full-resolution comparison around the best offset. Results contain `score`, `similarity`, `coverage`, `offset_frames` and `overlap_frames`.

## Duplicate policies

- Exact SHA256 match: `duplicate_exact` (`same_sha256`). Detected before Beets library import or tag move; the incoming file is quarantined as `duplicate_exact` without a review item, and the matched file identity is stored.
- Same version key + high similarity/coverage: `duplicate_acoustic` (`same_version_duplicate`). Incoming file is quarantined without review and no second catalog file is created.
- Different version key + high similarity/coverage: `review_similar_version` (`similar_different_version`). Creates a review item with both candidates; existing active file stays untouched.
- Medium similarity with title or version match: `review_possible_duplicate` (`possible_duplicate`). Creates a review item; nothing is merged or deleted.
- No eligible candidate: `no_match`; not persisted.

Similar audio with a different version key is never auto-deleted or auto-merged. Exact and acoustic duplicate handling never deletes the incoming audio file; it stays in quarantine.

## Persisted results

Alembic revision `0003_duplicate_checks` (also present in worker `SCHEMA`) adds `duplicate_checks`:

- `checked_at`, `decision`, `reason`, `source` (`import`, `recompute`, `upgrade`, `migration`);
- `incoming_sha256`, `incoming_path`, `incoming_version_key`;
- `matched_file_id`, `matched_recording_id`;
- `similarity`, `coverage`, `offset_frames`, `overlap_frames`, `score`, `same_version`;
- `details_json` with the full JSON result including `check_id` and thresholds.

Import processing stores results with source `import`; review details and `.reason.json` also include the full `duplicate_check` object for compatibility. The legacy `match`, `existing`, `incoming` and `version_key` fields remain in review details.

## Recomputation

`recompute_duplicates(db, config=None)` scans active files using stored fingerprints (no audio decoding), compares each file with earlier active files using the current thresholds, and persists found matches with source `recompute`. It never moves, merges or deletes files and does not create review items automatically; results remain in `duplicate_checks` for later inspection.

Command line:

```sh
python worker/watch_inbox.py --recompute-duplicates
```

The command prints the results as JSON and exits `0`. It acquires the worker lock and refuses to run while the daemon holds it. Repeated runs update the existing `recompute` row for the same incoming path, matched file and decision instead of adding duplicates. Invalid `MUSIC_DUPLICATE_*` values fail before directory or database access with exit code `2`.

## Tests

- `worker/test_duplicate_service.py`: config defaults/env validation, small positive/negative offsets, threshold overrides, store roundtrip.
- `worker/test_duplicate_policies.py`: exact/acoustic/similar-version/possible-duplicate policies, persistence fields and recomputation for existing same-version/different-version records.
- `worker/test_watch_inbox_metadata.py`, `worker/test_watch_inbox_version_protection.py`, `worker/test_duplicate_cli.py`: import integration, review details, persisted check rows and CLI recomputation.
- `tests/backend/test_migration_v3.py`: fresh/worker upgrade and downgrade of revision `0003_duplicate_checks`.
