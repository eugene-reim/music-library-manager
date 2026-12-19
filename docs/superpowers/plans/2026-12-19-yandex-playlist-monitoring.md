# Yandex Music Playlist Monitoring Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Monitor a configured Yandex Music playlist with user-authorized OAuth Device Flow, record diffs, and acquire newly added permitted tracks into `inbox` without deleting local files on removal.

**Architecture:** A stdlib-only Yandex client handles OAuth Device Flow, authorized playlist and track reads, and non-preview direct downloads. A monitor module stores snapshots, runs, changes and acquisition state in the catalog SQLite database using a schema migration, and atomically writes new files to `inbox` for the existing import worker.

**Tech Stack:** Python 3.12, standard library, SQLite WAL, existing catalog model, unittest.

**Spec:** GitHub Issue #35.

## Global Constraints

- Do not commit tokens, cookies, real playlist UUIDs, music, databases, logs or user data.
- Use only user-authorized APIs and permitted non-preview download links; never bypass DRM, access controls or rate limits.
- Removed playlist tracks never delete or modify local files.
- Write repository documentation and commits in English; chat with the user is Russian.
- No third-party Yandex Music downloader dependency; use only the standard library for the new client.
- Schema changes require a migration and a test against an existing v1 database.
- Do not touch the homelab server, running `music-catalog`, runtime data or `/home/eugene/.local/share/music-library-comparison-hpFIHh`.

## Review Focus

- Token and refresh token values must never appear in `repr`, logs, errors, exceptions or saved catalog state.
- `401/403` must pause polling until an explicit forced retry instead of retrying in a loop.
- `429` and `5xx` must stop after bounded retries and preserve the previous snapshot.
- Preview-only, unavailable or restricted tracks must not be downloaded and must be recorded with a clear status.
- Removed tracks must only update playlist state and history; existing local files and catalog rows must remain unchanged.
- Re-running a poll or acquisition after a partial failure must not duplicate snapshots, changes or inbox files.

---

### Task 1: Extend the catalog schema and add a v1 to v2 migration

**Files:**
- Modify: `worker/catalog_core.py`
- Test: `worker/test_yandex_playlist.py`

**Interfaces:**
- Consumes: existing `CatalogDB`, `SCHEMA`, `schema_meta`.
- Produces: `SCHEMA_VERSION = 2`, `YANDEX_PLAYLIST_SCHEMA`, tables `yandex_playlists`, `yandex_playlist_items`, `yandex_playlist_runs`, `yandex_playlist_changes`, `yandex_playlist_acquisitions`, and automatic migration when `CatalogDB` opens an older database.

- [ ] **Step 1: Write a failing migration test** that creates a v1 database with `SCHEMA`, inserts `schema_version=1` and one artist, opens it with `CatalogDB`, and asserts the artist remains and the new tables plus `schema_version=2` exist.
- [ ] **Step 2: Run the test and verify it fails** because the v2 tables and migration are missing.
- [ ] **Step 3: Add `SCHEMA_VERSION = 2`, the playlist tables and an idempotent migration helper** called from `CatalogDB.__init__`.
- [ ] **Step 4: Run the full test suite and verify it passes.**
- [ ] **Step 5: Commit.**

### Task 2: Implement the OAuth Device Flow and token storage

**Files:**
- Create: `worker/yandex_music_client.py`
- Test: `worker/test_yandex_music_client.py`

**Interfaces:**
- Produces: `Token`, `DeviceCode`, `HttpResponse`, `UrllibTransport`, `YandexOAuthClient`, `load_token_file`, `save_token_file`.
- `YandexOAuthClient.device_auth(on_code, timeout=None, poll_interval=None) -> Token` uses injected transport, `sleep` and `clock` for tests.

- [ ] **Step 1: Write failing tests** for device-code request, pending polling, successful token parse, timeout, token file roundtrip with `0600` permissions, and token redaction in `repr`.
- [ ] **Step 2: Run them and verify failure.**
- [ ] **Step 3: Implement the OAuth client and atomic token file helpers** without logging secret values.
- [ ] **Step 4: Run the full test suite and verify it passes.**
- [ ] **Step 5: Commit.**

### Task 3: Implement the minimal Yandex Music playlist and download client

**Files:**
- Modify: `worker/yandex_music_client.py`
- Test: `worker/test_yandex_music_client.py`

**Interfaces:**
- Produces: `PlaylistTrack`, `PlaylistSnapshot`, `DownloadOption`, `DownloadPayload`, `YandexMusicClient.fetch_playlist(playlist_uuid)`, `YandexMusicClient.download_track(track_id)`.
- Errors: `YandexMusicError`, `YandexAuthError`, `YandexRateLimitError`, `YandexUnavailableError`, `YandexRestrictedError`, `YandexProtocolError`.

- [ ] **Step 1: Write failing tests** for playlist fetch and track metadata normalization, header/token use, bounded `429`/`5xx` retries and `401` failure, malformed JSON handling, choosing the highest-bitrate non-preview MP3 option, resolving a direct link from download XML, and rejecting preview-only or unsupported options as restricted.
- [ ] **Step 2: Run them and verify failure.**
- [ ] **Step 3: Implement playlist, tracks, download-info, direct-link resolution and atomic download payload handling.**
- [ ] **Step 4: Run the full test suite and verify it passes.**
- [ ] **Step 5: Commit.**

### Task 4: Implement snapshot diff, acquisition state and one-way rules

**Files:**
- Create: `worker/yandex_playlist_monitor.py`
- Test: `worker/test_yandex_playlist_monitor.py`

**Interfaces:**
- Produces: `register_playlist`, `list_playlists`, `poll_playlist`, `process_acquisitions`, `run_loop`.
- `poll_playlist(db, playlist_uuid, client, inbox_dir, ...) -> dict` persists a run, snapshot changes and acquisition status.

- [ ] **Step 1: Write failing tests** for initial snapshot, unchanged poll, added, removed, re-added, moved and metadata-changed tracks, preservation of local files on removal, acquisition idempotency, exact local catalog match, ambiguous local match review state, restricted track status, auth pause and explicit force retry, and concurrent run rejection.
- [ ] **Step 2: Run them and verify failure.**
- [ ] **Step 3: Implement storage operations and monitor logic** using short SQLite transactions and atomic hidden-temp writes to `inbox`.
- [ ] **Step 4: Run the full test suite and verify it passes.**
- [ ] **Step 5: Commit.**

### Task 5: Add the command-line entrypoint and documentation

**Files:**
- Modify: `worker/yandex_playlist_monitor.py`
- Create: `worker/test_yandex_playlist_cli.py`

**Interfaces:**
- Produces CLI subcommands `init-auth`, `register`, `once` and `run` with configuration from arguments or environment variables.

- [ ] **Step 1: Write failing CLI tests** for argument wiring with injected transport/client factory, missing configuration errors, and no secret output.
- [ ] **Step 2: Run them and verify failure.**
- [ ] **Step 3: Implement the CLI and add an English operator note** describing environment variables, token file permissions, one-way behavior and limitations.
- [ ] **Step 4: Run the full test suite and verify it passes.**
- [ ] **Step 5: Commit.**
