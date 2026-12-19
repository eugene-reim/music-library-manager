# Metadata validation and MusicBrainz enrichment

The worker validates every incoming file and enriches metadata only when the match is unambiguous and explainable.

## Validation before import

`worker/metadata_pipeline.py` runs both checks before hashing, matching or importing:

1. `ffprobe` reads audio stream, duration and existing tags.
2. `ffmpeg -nostdin -v error -xerror -i <file> -map 0:a:0 -f null -` performs a full decode. A decode error quarantines the file as `decode_failed`.

Missing artist or title quarantines the file as `missing_metadata`. Existing tags are parsed with filename fallback before any MusicBrainz request.

## Comparison rules

Before applying a MusicBrainz recording candidate, the worker compares:

- title: exact normalized title, or a qualifier title only when an existing album matches an allowed release;
- artist: MusicBrainz credits must match the existing artist using normalized artist matching;
- album: when the existing file has an album, a non-compilation/non-live release must match it;
- albumartist, track number, disc number and date: compared when both the file and selected release provide a value;
- duration: candidate length is required and must be within `max(3 seconds, 2 percent of file duration)`;
- version: `version_type` and version flags from the existing title must equal the version classification of the candidate title.

Any mismatch, missing candidate duration, conflicting existing tag value or missing required metadata rejects that candidate. A similar title with a different version is never accepted automatically.

## Match decisions

`evaluate_musicbrainz_candidates` returns a JSON-safe decision:

- `outcome`: `matched` or `review_required`;
- `confidence`: `musicbrainz_exact` for one unambiguous corrected match, `manual_review` for review or manual override;
- `decided_at`: UTC ISO 8601 timestamp;
- `reason_code`: `exact_match`, `qualified_match`, `ambiguous_candidates`, `no_candidates`, `no_matching_candidate` or `manual_override`;
- `matched`: MusicBrainz recording ID, release ID, release group ID, ISRC and artist IDs when matched, otherwise `null`;
- `evidence.input`: existing metadata, duration and version classification;
- `evidence.comparisons`: field-by-field status and values for the selected match or single rejected candidate;
- `evidence.candidates`: evaluated candidate identifiers, status, rejection reasons and comparisons, plus candidate counters.

Exactly one eligible candidate is imported through the in-house library importer, which writes tags and safely moves the file under the canonical path contract. Zero eligible candidates or more than one eligible candidate sends the file to `quarantine/metadata_review/` and `review_queue` as `metadata_review`; existing tags are not rewritten.

## Decision storage

No schema change was required; decisions are stored in existing fields:

- review path: full `metadata_decision` in `review_queue.details_json`, a matching `.reason.json` beside the quarantined file, and `import_history` with outcome `metadata_review`;
- matched import: `metadata_decision` in `import_history.note`, confidence in `recordings.confidence` and file `source_type`, source URL pointing to the MusicBrainz recording;
- manual override: `manual_override_decision` with `manual_override` reason and override values in `import_history.note`, confidence `manual_review`;
- version collision and import failure details also carry the decision.

MusicBrainz unavailability keeps the existing retry behavior: the file stays in `inbox` and is retried later without losing data. Duplicate checks, exact/acoustic duplicate protection and manual override handling remain unchanged.

## Tests

`worker/test_metadata_pipeline.py` covers validation commands, decode failure, tag/filename extraction, exact/ambiguous/no-candidate decisions, duration/version/album/tag conflicts, qualifier matching, UTC timestamps and manual override decisions.

`worker/test_watch_inbox_metadata.py` covers the full `process_file` review path, version-conflict review, matched import history/decision content and manual override decision storage without network or real audio tools.
