# Library Path and Tag Contract Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Define and enforce canonical library paths and embedded tags compatible with Navidrome and Music Assistant, replace Beets in the new worker with an in-house deterministic importer, and preserve cover art and path stability across quality upgrades.

**Architecture:** Add `worker/library_contract.py` for path building, sanitization, validation and replacement path stability matching existing Beets path templates. Refactor `worker/tag_writer.py` contract for MP3/FLAC/M4A/OGG/Opus with compilation flag, empty-field cleanup and cover preservation. Add `worker/library_import.py` that writes tags via Mutagen, safely moves files into canonical paths without overwrite and returns import outcome; `watch_inbox.py` uses it instead of Beets. Remove Beets from new worker dependencies, image and docs; old `music-catalog` remains unchanged until separate cutover.

**Tech Stack:** Python 3.12, Mutagen, existing worker pipeline, unittest/pytest, ruff, CI, Docker/Podman.

**Spec:** GitHub Issue #13, approved design discussion and decision to remove Beets from the new worker.

## Global Constraints

- Albums use one release folder grouped by album artist, year and album.
- Singletons and compilations follow documented rules matching legacy paths.
- Multi-artist metadata uses tags and catalog relations, not duplicate files.
- Tag writer covers MP3, FLAC, M4A, OGG and Opus without polluting empty fields and preserves covers/unrelated tags.
- Tests verify tags, covers and path stability after upgrades.
- No Beets dependency in the new worker runtime, importer code, dependencies or image.
- Safe import never overwrites existing library files; unique recordings are never auto-deleted/moved.
- No secrets/music/databases in git; English docs/commits; Russian chat; no em/en dashes in repository files.

## Review Focus

- Path contract matches existing config templates, sanitizes dangerous names, rejects traversal/absolute paths and keeps replacement directory/stem stable while changing extension.
- Multi-artist path uses primary/albumartist only; all artists remain in tags/catalog.
- Tag writer covers all five formats, clears stale/empty/zero fields, writes compilation only when true and preserves embedded covers/unrelated tags.
- In-house importer writes tags before move, uses no-overwrite safe move, handles failures without data loss and integrates with existing process_file/review/pipeline tests.
- Beets references removed from new worker runtime/deps/image and docs updated with migration/compatibility notes.

---

### Task 1: Path contract module and tests

**Files:** `worker/library_contract.py`, `worker/test_library_contract.py`.
- [ ] Write failing tests for album/compilation/singleton paths, year/track fallbacks, sanitization/traversal rejection, multi-artist path, replacement path stability.
- [ ] Implement module; commit.

### Task 2: Tag writer format/covers/compilation contract

**Files:** `worker/tag_writer.py`, `worker/test_tag_writer.py`.
- [ ] Write failing tests for five formats, empty/stale cleanup, compilation, cover/unrelated preservation, dispatch.
- [ ] Implement/refactor; commit.

### Task 3: In-house library importer replacing Beets

**Files:** `worker/library_import.py`, `worker/watch_inbox.py`, tests, `worker/test_library_import.py`, existing watch tests updated.
- [ ] Write failing tests for tag-before-move, canonical path, no overwrite, failure cleanup, and integration.
- [ ] Implement safe importer, remove Beets code/config use from new worker; commit.

### Task 4: Remove Beets runtime/docs/ADR and full verification/review/merge

**Files:** `pyproject.toml`, `Dockerfile`, `docs/decisions/0004-library-path-and-tag-contract.md`, `docs/library-contract.md`, README/current-state/architecture/deployment references.
- [ ] Remove Beets from worker extra/image/docs, document contract and removal decision.
- [ ] Full verification, review/fix/re-review, PR, CI, merge, project status.
