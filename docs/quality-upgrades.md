# Quality passport and Lossless upgrade queue

`worker/quality_service.py` tracks measured file quality, creates Lossy upgrade candidates and applies explicit Lossless replacements without transcoding or metadata inflation.

## Quality ranks

`QUALITY_RANK_TITLES` defines four ranks:

1. `24-bit Lossless`
2. `16-bit Lossless`
3. `MP3 320 kbps or other 320 kbps Lossy`
4. `Lower Lossy`

`validate_quality_fields(row)` checks measured fields before any passport or replacement operation:

- codec must be present and match the lossless flag (FLAC/ALAC/WavPack/APE/AIFF/PCM are lossless, others are Lossy);
- bitrate, sample rate, bit depth and duration must be positive when present;
- rank 1 requires lossless and bit depth at least 24;
- rank 2 requires lossless and rejects bit depth 24 or higher;
- rank 3 requires Lossy with bitrate at least 300000;
- rank 4 requires Lossy with bitrate missing or below 300000.

Invalid combinations raise `QualityError`. The service never rewrites codec, bitrate, sample rate, bit depth, rank or lossless fields; it only copies them into passports and compares them. There is no transcode path.

`quality_passport(row)` returns a copy of measured quality fields, SHA256, fingerprint algorithm/presence, source info, status and revision plus the human rank title.

## Lossy upgrade candidates

`ensure_lossy_candidate(db, file_id, source_url=None, source_type=None, note=None)`:

- returns no candidate for lossless files;
- creates one `quality_upgrades` row per recording/current file with `desired_rank=2`, `status=pending`, `revision=1` when missing;
- links unlinked `sources` rows for the file to `quality_upgrade_id` and inserts a linked source when a known source URL/type is provided and no linked source exists.

`CatalogDB.record_import` calls this automatically for every Lossy import and returns `quality_upgrade_id`. Lossless imports create no candidate.

`scan_quality_upgrades(db)` validates all active files, creates missing candidates for active Lossy files, links existing sources and is idempotent: repeated scans report `created=0` and do not duplicate candidates or source rows. It never scans inactive files as candidates.

`list_quality_upgrades(db, status=None)` joins recording metadata, current file passport and linked sources for the upgrade UI/API.

## Applying a replacement

`apply_quality_upgrade(db, upgrade_id, new_file_id, delete_old_copy=False, confirm_delete_old_copy=False)`:

- requires the upgrade to be `pending` or `candidate_ready` and `new_file_id` to equal `candidate_file_id`;
- validates both files and requires current file `active`, candidate `pending_replacement`, same `recording_id` (therefore same version) and strictly better quality rank;
- updates old file to `replaced` with `replaced_by_file_id` and increments revisions; candidate becomes `active`; upgrade becomes `applied` keeping the candidate link;
- with `delete_old_copy=True` requires `confirm_delete_old_copy=True`; without confirmation it refuses before changing anything; confirmed transition marks old file `purged`;
- never modifies recording identity, `version_key`, version type/flags, existing history rows or measured quality fields;
- appends an `import_history` row with outcome `quality_upgrade_applied` and JSON audit details: upgrade ID, old/new file IDs, recording ID, version key/type/flags, old/new ranks, quality labels, SHA256, paths, deletion flag, old/new statuses and timestamp;
- performs database state transitions only. Physical file movement and deletion remain worker job responsibilities in the future job layer.

## Recomputing existing records

Command line while writers are stopped or from a maintenance window:

```sh
python worker/watch_inbox.py --scan-quality
```

The command acquires the existing worker lock, validates and scans active files, links sources and creates missing candidates, prints a JSON summary (`created`, `existing`, `linked_sources`, `candidates`) and exits `0`. It never moves or deletes audio files.

## Tests

`worker/test_quality_service.py` covers ranks and validation, passport copies, Lossy/Lossless import candidates, source linking, idempotent scan, CLI scan, replacement retention/purge, recording/version/history preservation, audit rows and rejection of wrong recording, wrong status, worse rank, unconfirmed delete and inflated metadata.

`worker/test_quality_schema.py` covers fresh worker schema v4 quality columns and migration from an existing v3 worker catalog without data loss.
