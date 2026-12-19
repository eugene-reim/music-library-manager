# Metadata Validation and MusicBrainz Enrichment Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Extract metadata validation and MusicBrainz matching into a tested worker pipeline that compares existing tags, album, duration and version, persists an explainable confidence decision with timestamp/identifiers/evidence, and sends ambiguous or conflicting candidates to review without overwriting metadata.

**Architecture:** Add `worker/metadata_pipeline.py` containing FFprobe/full-decode validation, metadata extraction and conservative MusicBrainz candidate evaluation returning a JSON-safe decision plus selected raw candidate. Update `worker/watch_inbox.py` to import validation/extraction and use the evaluator for auto-enrichment or review. Persist decisions in existing schema fields (`review_queue.details_json`, `import_history.note`, `recordings.confidence`) with no new migration.

**Tech Stack:** Python 3.12, existing worker pipeline, FFprobe/FFmpeg, MusicBrainz API, SQLite `CatalogDB`, unittest, numpy, ruff, CI.

**Spec:** GitHub Issue #8, `docs/architecture.md`, `docs/domain-model.md` and the approved design discussion.

## Global Constraints

- FFprobe and full decode validation (`ffmpeg -xerror`) run before import.
- MusicBrainz candidates produce a structured stored confidence decision.
- Ambiguous candidates and conflicts enter the review queue instead of overwriting metadata.
- Existing tags, album, duration and version are compared before applying a match.
- Results include timestamp, matched identifiers and evidence.
- No schema change or new migration in this task; persist in existing JSON/confidence fields.
- Manual overrides and version collision behavior remain intact.
- MusicBrainz unavailable still retries without losing the file.
- No secrets, tokens, music or databases in git; English docs/commits; Russian chat; no em/en dashes in repository files.

## Review Focus

- Ambiguous/no-match/conflicting candidates must not create recordings, overwrite tags or import files, and must persist full evidence in the review queue.
- Duration tolerance, version type/flags, album matching and tag comparisons must reject mismatches conservatively while accepting exact matches.
- Decision evidence must be JSON-safe and include UTC timestamp, matched MusicBrainz identifiers and field-by-field comparisons.
- Existing process_file behavior for decode failure, missing metadata, duplicates, overrides and MusicBrainz retry must remain compatible.
- Integration tests must verify stored decision contents in both match and review paths without real network or beets execution.

---

### Task 1: Metadata validation and extraction module

**Files:**
- Create: `worker/metadata_pipeline.py`
- Create: `worker/test_metadata_pipeline.py`
- Modify: `worker/watch_inbox.py` (import validation/extraction from module, remove duplicate definitions)

**Interfaces:**
- Produces: `ffprobe_metadata(path)`, `validate_audio(path)`, `parse_filename(path, strip_track_number=True)`, `extract_metadata(path, tags)` in `worker/metadata_pipeline.py`; `validate_audio` must run FFprobe and full decode with `-xerror`.

- [ ] Write failing unit tests for successful validation (both commands and `-xerror`), decode failure rejection, metadata parsing from tags/filename and missing fields.
- [ ] Run new tests and verify red.
- [ ] Implement module functions and switch `watch_inbox.py` imports.
- [ ] Run worker and full tests; commit.

### Task 2: Conservative MusicBrainz comparison and confidence decision

**Files:**
- Modify: `worker/metadata_pipeline.py`
- Modify: `worker/test_metadata_pipeline.py`

**Interfaces:**
- Produces: `evaluate_musicbrainz_candidates(metadata: dict, version: dict, duration: float, recordings: list[dict], decided_at: str | None = None) -> dict` returning `{"decision": {...}, "recording": dict | None, "release": dict | None}` where `decision` contains `outcome` (`matched`/`review_required`), `confidence` (`musicbrainz_exact`/`manual_review`), `decided_at`, `reason_code`, `matched` identifiers, and `evidence` comparisons/candidates.

- [ ] Write failing tests for exact match, ambiguous candidates, no candidates, duration mismatch, version mismatch, album mismatch, tag mismatch, qualifier match with album and missing duration rejection.
- [ ] Verify red.
- [ ] Implement candidate comparison/evaluation with UTC timestamp, identifiers, field comparisons and limited candidate evidence.
- [ ] Verify green; commit.

### Task 3: Integrate pipeline decision persistence into watch_inbox

**Files:**
- Modify: `worker/watch_inbox.py`
- Create: `worker/test_watch_inbox_metadata.py`

**Interfaces:**
- Consumes: `worker/metadata_pipeline.py` from Tasks 1-2.
- Produces: review `details_json` with `metadata_decision` for ambiguous/conflicting/no-match cases; import history note with `metadata_decision` and `recordings.confidence` for matches; integration tests patching external commands/network/beets.

- [ ] Write failing integration tests for ambiguous review path (decision stored, no recording/import, file unchanged in quarantine) and matched path (history/decision identifiers/timestamp/evidence stored).
- [ ] Verify red.
- [ ] Wire evaluator into `process_file`, preserving overrides, duplicate and retry behavior.
- [ ] Run worker/full tests; commit.

### Task 4: Documentation and full verification

**Files:**
- Create: `docs/metadata-pipeline.md`
- Modify: `README.md`
- Modify: `docs/current-state.md`

- [ ] Document metadata validation, comparison rules, decision storage fields and review behavior.
- [ ] Link docs and update current state.
- [ ] Run full verification: ruff, backend/repository pytest, worker unittest, frontend checks if relevant, `git diff --check`.
- [ ] Whole-branch review, fix pass/scoped re-review if needed, PR, CI and merge.
