# Yandex Music Client Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Extend `worker/yandex_music_client.py` with typed authorization state, favorites, track and album methods, safe external token loading/masking and improved rate-limit/Retry-After handling while keeping existing OAuth, playlist and download functionality green.

**Architecture:** Keep one standard-library client in `worker/yandex_music_client.py`. Add typed frozen dataclass models and shared response/track normalization helpers, token source helpers with masking, and retry parsing for delta/HTTP-date Retry-After. Playlist monitor imports remain compatible; future sync jobs can call the typed methods.

**Tech Stack:** Python 3.12 standard library, unittest/FakeTransport local mocks, ruff, pytest.

**Spec:** `docs/superpowers/specs/2026-12-19-yandex-music-client-design.md`

## Global Constraints

- No new runtime dependency; `yandex-music-downloader` and third-party Yandex libraries are forbidden.
- Keep existing public names and monitor behavior: Token, PlaylistTrack, PlaylistSnapshot, DownloadOption, DownloadPayload, YandexMusicClient methods, YandexOAuthClient, load_token_file, save_token_file.
- All API/download URLs use HTTPS; preserve same-origin redirect check, credential rejection, download host allowlist and non-preview MP3 selection. No cookies or access-control bypass.
- Tokens/secrets never appear in logs, SQLite, API, audit, exceptions, reprs or committed fixtures. Tests use fake values such as token-secret-value.
- Token source precedence: explicit source file, then YANDEX_MUSIC_TOKEN_FILE, then YANDEX_MUSIC_ACCESS_TOKEN, else YandexAuthError; file permissions reject group/world-readable files.
- Retry-After supports non-negative delta seconds and HTTP dates, capped at 86400 seconds; 429/5xx/network retry bounded by max_retries; 401/403/404 no retry.
- Canonical `Track.track_id` is `<numeric_id>:<album_id>` when an album id is known, otherwise `<numeric_id>`. Track keys accept optional single album suffix; album ids are positive numeric strings.
- Favorites use one full-list request without pagination parameters until the API contract adds paging.
- Missing requested tracks/albums return unavailable empty placeholders; malformed response raises YandexProtocolError; a chunk failure fails the whole call.
- No em/en dashes in repository files; English docs/code/commits; Russian chat.

## Review Focus

1. Favorites response shape variants and missing/partial details: task 3 tests list, `tracks` and `library.tracks` shapes, enrichment, dedup, unavailable placeholders and malformed payloads.
2. Retry-After HTTP-date/timezone/cap and 5xx/network retry behavior: task 1 tests seconds, HTTP date with injectable clock, >86400 cap, past/invalid fallback, exhaustion retry_after on typed errors and no retry on 401/403/404.
3. Token leaks through repr, exceptions, env whitespace or redaction: task 1 tests client/OAuth/token/device reprs, redact_secrets longest-first, empty/missing sources, file permission failure and error text with no secret.
4. Chunk boundaries over 100 IDs and partial failure: task 2 tests 101 IDs -> two requests, requested order/dedup, missing requested items placeholders, and second-chunk error returning no partial result.
5. Canonical track identity across playlist/favorites/get_tracks/download: task 2 and task 3 tests composite and numeric keys, album selection, `download_track("101:201")` compatibility and no duplicate IDs.

---

### Task 1: Token sources, masking and retry/rate-limit contract

**Files:**
- Modify: `worker/yandex_music_client.py`
- Modify: `worker/test_yandex_music_client.py`

**Interfaces:**
- Produces `mask_secret(value: Optional[str]) -> str` (`"***"` for non-empty secret, `""` otherwise) and `redact_secrets(text: str, secrets: Sequence[str]) -> str` (replace all non-empty secrets longest-first with `"***"`).
- Produces `load_token(source: Optional[Union[str, Path]] = None, *, env: Optional[Mapping[str, str]] = None) -> Token`.
- Produces `Token.expires_at` property (`obtained_at + expires_in` when `expires_in` positive else `None`) and `Token.is_expired(now: Optional[float] = None) -> bool` (False when no expiry; `now >= expires_at` otherwise).
- Produces `MAX_RETRY_AFTER = 86400.0`; `YandexUnavailableError(message: str, retry_after: Optional[float] = None)` with `.retry_after`.
- Produces `YandexMusicClient(..., clock: Callable[[], float] = time.time)` keyword arg; `YandexMusicClient.__repr__` shows masked token; `YandexOAuthClient.__repr__` hides client secret; existing DeviceCode repr stays safe.
- Retry behavior: 429/5xx parse `Retry-After` seconds or HTTP date relative to `clock()`; valid positive delay overrides exponential backoff, capped 86400; exhausted 429 raises `YandexRateLimitError(..., retry_after)`; exhausted 5xx/network raises `YandexUnavailableError(..., retry_after)`; 401/403/404 not retried.

- [ ] **Step 1: Write failing tests in `worker/test_yandex_music_client.py`**

Add tests:
- `test_load_token_prefers_explicit_file_then_env_file_then_env_access_token` (explicit file beats env file; env file beats direct env; direct env trimmed; fake secrets only);
- `test_load_token_rejects_missing_empty_and_whitespace_sources_without_echoing_values`;
- `test_token_expiry_properties_and_expired_check`;
- `test_reprs_and_redaction_never_expose_fake_secrets` (Token, YandexMusicClient, YandexOAuthClient, DeviceCode, mask_secret, redact_secrets includes overlapping secret);
- update/add retry tests:
  - existing `test_retry_after_header_is_capped` expects `[86400.0]`;
  - `test_retry_after_http_date_uses_clock_and_5xx_honors_header`;
  - `test_exhausted_retry_errors_expose_retry_after_and_auth_not_retried`;
  - update existing 5xx/exhaustion assertions as needed; preserve existing 429/5xx/retry/auth tests.

- [ ] **Step 2: Run focused tests and verify RED**

Run: `.venv/bin/python -m unittest discover -s worker -p 'test_yandex_music_client.py' -q`
Expected: FAIL importing new helpers / missing retry_after / cap assertion mismatch.

- [ ] **Step 3: Implement token helpers, masking, reprs and retry parsing**

Use stdlib `email.utils.parsedate_to_datetime` for HTTP dates, injectable `clock` default `time.time`, normalize naive dates as UTC, cap via `MAX_RETRY_AFTER`. Keep existing sleep/retry loop; 5xx/429 use parsed delay when valid. Update `YandexUnavailableError` and call sites; add safe reprs/redaction without ever storing secrets in messages. Ensure `load_token` uses existing `load_token_file` permission rules.

- [ ] **Step 4: Run focused tests and verify GREEN**

Run: `.venv/bin/python -m unittest discover -s worker -p 'test_yandex_music_client.py' -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add worker/yandex_music_client.py worker/test_yandex_music_client.py
git commit -m "feat: add safe token sources and retry metadata to Yandex client"
```

---

### Task 2: Typed tracks, albums and shared normalization

**Files:**
- Modify: `worker/yandex_music_client.py`
- Modify: `worker/test_yandex_music_client.py`

**Interfaces:**
- Produces frozen dataclasses:
  - `Track(track_id: str, title: str, artists: Tuple[str, ...], album: Optional[str], album_id: Optional[str], duration_ms: Optional[int], available: bool = True, isrc: Optional[str] = None)`
  - `Album(album_id: str, title: str, artists: Tuple[str, ...], year: Optional[int] = None, track_count: Optional[int] = None, available: bool = True)`
- Produces `YandexMusicClient.get_tracks(track_ids: Sequence[str]) -> List[Track]` and `YandexMusicClient.get_albums(album_ids: Sequence[str]) -> List[Album]`.
- Validation: `get_tracks` accepts strings matching `^\d+(?::[^\s:]+)?$` after strip, rejects empty sequence/non-string/invalid with `ValueError`; deduplicates by canonical key preserving first order; chunks 100 with form `track-ids`. `get_albums` accepts positive ASCII digit strings, rejects empty/invalid with `ValueError`; deduplicates preserving order; chunks 100 with form `album-ids`.
- Missing track IDs return unavailable empty Track with requested key; missing album IDs return unavailable placeholder with requested album_id and empty fields. Malformed item/list raises `YandexProtocolError`. Any chunk error fails whole call.
- `fetch_playlist` reuses shared full-track normalization and keeps PlaylistTrack fields/order/tests.

- [ ] **Step 1: Write failing tests**

Add tests:
- `test_get_tracks_validates_ids_chunks_over_100_preserves_order_and_dedups`;
- `test_get_tracks_returns_unavailable_placeholders_for_missing_items_and_uses_canonical_keys` (numeric and `101:201` forms, album selection by suffix);
- `test_get_albums_validates_ids_chunks_over_100_preserves_order_and_unavailable_placeholders` (year/track_count/artists/available);
- `test_get_tracks_and_albums_reject_malformed_responses_and_chunk_failure_returns_no_partial_results`;
- `test_playlist_fetch_keeps_existing_playlist_track_contract_using_shared_normalization`.

- [ ] **Step 2: Run focused tests and verify RED**

Run: `.venv/bin/python -m unittest discover -s worker -p 'test_yandex_music_client.py' -q`
Expected: FAIL missing Track/Album/methods.

- [ ] **Step 3: Implement models, validators, batch methods and shared normalization**

Extract a private helper for normalizing full track dicts/album selection used by playlist, favorites and `get_tracks`. POST `/tracks` and `/albums` through `_request_json`/`_request_raw` auth layer. Build requested-order maps, placeholders for missing items, raise typed protocol errors on malformed entries. Keep `PlaylistTrack` dataclass fields unchanged; `DownloadOption`/payload untouched.

- [ ] **Step 4: Run focused tests and verify GREEN**

Run: `.venv/bin/python -m unittest discover -s worker -p 'test_yandex_music_client.py' -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add worker/yandex_music_client.py worker/test_yandex_music_client.py
git commit -m "feat: add typed Yandex track and album API methods"
```

---

### Task 3: Authorization state and favorites

**Files:**
- Modify: `worker/yandex_music_client.py`
- Modify: `worker/test_yandex_music_client.py`

**Interfaces:**
- Produces frozen dataclass `AccountStatus(authenticated: bool, uid: Optional[int], login: Optional[str], display_name: Optional[str], service_available: bool, token_expires_at: Optional[float])`.
- Produces `YandexMusicClient.get_account_status() -> AccountStatus`:
  - GET `/account/status`; accept top-level account dict or `result.account`; missing/non-dict account or missing/invalid positive uid raises `YandexProtocolError`;
  - optional login/display_name trimmed non-empty or None;
  - `service_available` from account boolean then outer result boolean, default True;
  - `authenticated=True`, `token_expires_at` from Token expiry if client built with Token else None; 401/403 YandexAuthError.
- Produces `YandexMusicClient.fetch_favorite_tracks(uid: Optional[int] = None) -> List[Track]`:
  - invalid explicit uid raises `ValueError`; omitted uid resolves via `get_account_status().uid`;
  - GET `/users/{uid}/likes/tracks` once; accept result list, `{"tracks": [...]}`, or `{"library": {"tracks": [...]}}`; malformed raises `YandexProtocolError`;
  - normalize full/short entries, enrich missing keys via batch track helper, preserve first order and dedup, unavailable entries retained as placeholders.

- [ ] **Step 1: Write failing tests**

Add tests:
- `test_account_status_parses_top_level_and_nested_account_shapes_with_expiry_and_service_flag`;
- `test_account_status_requires_uid_and_maps_unauthorized_to_auth_error`;
- `test_fetch_favorite_tracks_resolves_uid_and_parses_list_tracks_and_library_shapes`;
- `test_fetch_favorite_tracks_enriches_short_entries_preserves_order_dedups_and_keeps_unavailable`;
- `test_fetch_favorite_tracks_rejects_invalid_uid_shape_and_malformed_entries_without_token_leak`.

- [ ] **Step 2: Run focused tests and verify RED**

Run: `.venv/bin/python -m unittest discover -s worker -p 'test_yandex_music_client.py' -q`
Expected: FAIL missing AccountStatus/methods.

- [ ] **Step 3: Implement account/favorites methods and parsers**

Store only token expiry metadata on client (not token value in repr). Implement safe bool parsing (`isinstance(value, bool)`), positive int uid, response shape extraction and reuse `get_tracks`/shared normalization for enrichment/placeholders. Ensure request path stamps uid with URL encoding and no extra pagination params.

- [ ] **Step 4: Run focused tests and verify GREEN**

Run: `.venv/bin/python -m unittest discover -s worker -p 'test_yandex_music_client.py' -q`
Expected: PASS; run worker monitor tests once to confirm compatibility.

- [ ] **Step 5: Commit**

```bash
git add worker/yandex_music_client.py worker/test_yandex_music_client.py
git commit -m "feat: add Yandex authorization state and favorites methods"
```

---

### Task 4: Documentation and full verification

**Files:**
- Create: `docs/yandex-music-client.md`
- Modify: `docs/yandex-playlist-monitor.md`, `docs/architecture.md`, `docs/current-state.md`, `README.md`, `worker/README.md`

**Interfaces:**
- Documentation covers typed models/methods, response shape assumptions, token sources/precedence, masking/redaction helpers, Retry-After/retry semantics, security boundaries, local-mock tests and compatibility with playlist monitor.

- [ ] **Step 1: Update docs**

Document `load_token` env variables `YANDEX_MUSIC_TOKEN_FILE` and `YANDEX_MUSIC_ACCESS_TOKEN`, method endpoints/paths and typed fields, canonical track IDs, missing-item placeholders, chunk failure behavior, token masking/reprs and retry/error attributes. Update README docs list and current state; mention no sync jobs/scheduler yet.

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
git add docs/yandex-music-client.md docs/yandex-playlist-monitor.md docs/architecture.md docs/current-state.md README.md worker/README.md
git commit -m "docs: document Yandex Music client contract"
```
