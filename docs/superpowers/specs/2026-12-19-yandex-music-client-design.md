# Yandex Music Client Design

## Status

Draft for approval before the implementation plan.

## Intent

Extend the existing in-house Yandex Music client in `worker/yandex_music_client.py` so future synchronization jobs can read authorization state, favorites, tracks, albums and download information through one typed, safe and rate-limit-aware client without any dependency on `yandex-music-downloader`.

Issue #15 acceptance:

- Typed client covers authorization state, favorites, tracks, albums and download info needed by sync.
- Token is loaded from an external secret source and masked in logs.
- Rate limits and retries are handled.
- No API bypass, cookie theft, access-control circumvention exists.
- Client tests use recorded anonymous fixtures or local mocks, never real tokens.

## Goals

- Keep the existing OAuth Device Flow, playlist monitoring and downloadable-track behavior working.
- Add typed models and public methods for account/authorization state, favorite tracks, standalone track lookup and album lookup.
- Reuse one normalization path for playlist tracks, favorites, track batches and album metadata so parsing rules do not drift.
- Support token loading from the existing strict token JSON file (`YANDEX_MUSIC_TOKEN_FILE`) and a direct environment secret (`YANDEX_MUSIC_ACCESS_TOKEN`) while keeping tokens out of reprs, logs, errors and audit.
- Parse `Retry-After` as delta seconds or HTTP date on `429` and `5xx` responses, honor it with bounded retries, and expose the remaining retry delay on terminal errors for future job runtime integration.
- Add local-mock tests for every new method, redaction behavior, retry/rate-limit behavior and existing monitor compatibility.

## Non-goals

- Implementing Yandex sync jobs, scheduler, catalog matching, API endpoints or web screens. Those belong to later tasks (#16-#19).
- Implementing playlist monitor changes beyond preserving its current API and behavior.
- Automatic token refresh or background token renewal. The existing Device Flow token file remains the external authorization source; expired or rejected tokens raise a safe authorization error until the operator re-authorizes.
- Downloading restricted, DRM-protected, preview-only or encrypted streams, bypassing rate limits, using browser cookies or scraping private web sessions.
- Caching API responses, parallel downloads or background HTTP delivery.
- Adding a third-party Yandex Music library.

## Constraints

- Python 3.12 standard library only in the client; no `yandex-music-downloader`, no new runtime dependency.
- All requests use HTTPS to the configured API base URL or the existing allowlisted download hosts; redirects stay same-origin HTTPS or are refused.
- Tokens never enter logs, SQLite, API responses, audit, exceptions, reprs or test fixtures. Tests use obviously fake values such as `token-secret-value`.
- No real tokens, cookies or recorded private responses are committed. Fixtures are anonymous local dictionaries or small synthetic payloads.
- Keep existing public names used by `worker/yandex_playlist_monitor.py`: `Token`, `PlaylistTrack`, `PlaylistSnapshot`, `DownloadOption`, `DownloadPayload`, `YandexMusicClient.fetch_playlist`, `get_download_options`, `choose_download_option`, `resolve_direct_url`, `download_track`, `YandexOAuthClient`, `load_token_file`, `save_token_file`.
- No em/en dashes in repository files; English docs/code/commits; Russian chat.

## Resolved builder-check decisions

The following calls were settled in the design before planning:

- Favorites use one full-list request without pagination parameters until the API contract adds paging.
- `Track.track_id` is the canonical `<numeric_id>:<album_id>` or `<numeric_id>` key, shared by playlist, favorites, track batches and downloads.
- Missing requested albums return unavailable placeholders, matching missing track behavior.
- `service_available` is read from `account.service_available`, then outer `result.service_available`, defaulting to `True`.
- Invalid album/track arguments raise `ValueError`; album IDs are numeric strings and track keys allow an optional single album suffix.
- A failure in any chunk fails the whole call; partial chunk results are never returned.

## Approaches considered

### 1. Extend the existing client in place (chosen)

Add typed models, methods and token source helpers to `worker/yandex_music_client.py`, keeping one HTTP/error/retry layer. Reuse helpers for track normalization.

Chosen because the existing client already implements secure OAuth, token file permissions, safe redirects, download host checks, retry loops and playlist normalization. A second client would duplicate those safety rules and risk divergence.

### 2. New separate sync client module

Create a second client for favorites/albums while keeping the old client for the monitor.

Rejected: duplicate authorization headers, retry logic, redirect checks and error classes.

### 3. Wire the client into worker jobs now

Implement Yandex sync as persisted jobs immediately.

Rejected for #15: the issue asks for the client contract; snapshot diffing, matching, acquisition and scheduling are separate tasks #16-#19.

## Client contract

### Typed models

Add frozen dataclasses in `worker/yandex_music_client.py`:

- `AccountStatus`: `authenticated: bool`, `uid: Optional[int]`, `login: Optional[str]`, `display_name: Optional[str]`, `service_available: bool`, `token_expires_at: Optional[float]`. No token values in fields or repr.
- `Track`: `track_id: str`, `title: str`, `artists: Tuple[str, ...]`, `album: Optional[str]`, `album_id: Optional[str]`, `duration_ms: Optional[int]`, `available: bool`, `isrc: Optional[str]`.
- `PlaylistTrack`: keep existing fields (`track_id`, `position`, `title`, `artists`, `album`, `duration_ms`, `album_id`, `available`, `isrc`) for monitor compatibility. Normalization returns shared intermediate data and constructs either `Track` or `PlaylistTrack`.
- `FavoriteTrack` may be represented as `Track` with the original favorite order preserved; deduplicate by track key (`<id>:<album_id>` or `<id>`) while keeping first occurrence, matching playlist normalization.
- `Album`: `album_id: str`, `title: str`, `artists: Tuple[str, ...]`, `year: Optional[int]`, `track_count: Optional[int]`, `available: bool`.
- Existing `DownloadOption`, `DownloadPayload`, `Token`, `DeviceCode`, `PlaylistSnapshot` remain compatible. `Token` gains an `expires_at` property (`obtained_at + expires_in` when `expires_in` is positive) and a safe expired check; values stay out of repr.

### Authorization state

`YandexMusicClient.get_account_status() -> AccountStatus`:

- calls `GET /account/status` through the authenticated request layer;
- accepts either a top-level account object or `result.account`; non-dict/missing account shape raises `YandexProtocolError`;
- extracts integer `uid` (missing/invalid raises `YandexProtocolError` because sync needs a stable user identity) and optional non-empty `login` and `display_name`;
- `service_available` is read from a boolean `service_available` field on the account object or on the outer result, in that order; when neither is present it defaults to `True`, and an explicit `False` produces `service_available=False`;
- computes `authenticated=True` after a successful 2xx response and includes local token expiry metadata (`token_expires_at`); 401/403 raises `YandexAuthError` through the request layer;
- never stores or returns the token.

If the client was constructed with a plain string token rather than a `Token`, `token_expires_at` is `None`.

### Favorites

`YandexMusicClient.fetch_favorite_tracks(uid: Optional[int] = None) -> List[Track]`:

- if `uid` is omitted, calls `get_account_status()` and uses its `uid`;
- calls `GET /users/{uid}/likes/tracks` once; the contract treats one response as the complete favorites list with no pagination parameters (this matches the endpoint's library-style response; if the API later adds paging a separate change will add it);
- accepts the known response shapes: a list of short/full tracks, `{"tracks": [...]}` or `{"library": {"tracks": [...]}}` under `result`;
- normalizes short entries containing `id`/`album_id` and enriches them through the batch track endpoint when needed; preserves first-seen order and deduplicates by track key;
- unavailable tracks remain in the typed result with `available=False` and empty metadata when the API omits details, never dropped silently;
- invalid response shape raises `YandexProtocolError` with a safe message.

### Track and album identities

`Track.track_id` is the canonical request key used across playlist, favorites and sync:

- `<numeric_id>:<album_id>` when an album id is known (the same key `PlaylistTrack.track_id` already uses and downloads accept);
- plain `<numeric_id>` when no album id is known.

`get_tracks` and `download_track` accept both forms. Input validation rejects non-string/empty/whitespace/control-character IDs; the track portion must be ASCII digits, and an optional album suffix must be a non-empty token without whitespace or a second colon. Album IDs are positive ASCII numeric strings. Invalid arguments raise `ValueError`; malformed API responses raise `YandexProtocolError`.

### Tracks and albums

`YandexMusicClient.get_tracks(track_ids: Sequence[str]) -> List[Track]`:

- rejects empty/invalid IDs with `ValueError`; chunks requests at 100 keys;
- calls `POST /tracks` with form field `track-ids` (same contract used by playlist enrichment);
- returns typed tracks in requested first-seen order, deduplicating by canonical track key; each result keeps the canonical key requested/derived from the short entry; missing details are represented as unavailable empty-metadata tracks;
- a failure in any chunk fails the whole call with the typed error; partial chunk results are never returned;
- reuses one normalization helper with `fetch_playlist` and favorites.

`YandexMusicClient.get_albums(album_ids: Sequence[str]) -> List[Album]`:

- rejects empty/invalid IDs with `ValueError`, chunks at 100, calls `POST /albums` with form field `album-ids`;
- returns typed albums in requested order with id, title, joined artist names, positive year when present, positive track count when present and availability flag;
- requested albums absent from the response are returned as unavailable placeholders `Album(album_id=requested, title="", artists=(), year=None, track_count=None, available=False)` so later sync can see missing/restricted albums; malformed items/response shape raise `YandexProtocolError`;
- a failure in any chunk fails the whole call; partial chunk results are never returned.

`get_download_options`, `choose_download_option`, `resolve_direct_url` and `download_track` keep their existing contract and security checks.

### Token loading and masking

Add `load_token(source: Optional[Union[str, Path]] = None, *, env: Optional[Mapping[str, str]] = None) -> Token`:

- if explicit `source` is given, load via `load_token_file(source)`;
- else if `YANDEX_MUSIC_TOKEN_FILE` is set and non-empty, load that file via `load_token_file`;
- else if `YANDEX_MUSIC_ACCESS_TOKEN` is set and non-empty, return `Token(access_token=value)` with no refresh token or expiry;
- else raise `YandexAuthError("Yandex Music token source is not configured")`;
- file source takes precedence over direct env token; direct env token is trimmed and empty/whitespace is rejected;
- errors never include file contents, token values or raw environment values.

Masking rules:

- `Token`, `DeviceCode`, `YandexOAuthClient` and `YandexMusicClient` reprs never include access/refresh/device tokens or client secrets; client repr shows a fixed masked marker such as `token='***'`.
- Client exceptions and safe log helpers never interpolate request headers or token values.
- Add `mask_secret(value: Optional[str]) -> str` returning `"***"` for non-empty secrets and `""` for empty values, and `redact_secrets(text: str, secrets: Sequence[str]) -> str` replacing any non-empty secret occurrences with `"***"` for caller-safe logging; tests verify fake secrets do not survive.
- Existing token file behavior stays: atomic write, parent directory `0700`, file `0600`, reject group/world-readable files on load.

### Retry and rate limits

Keep synchronous bounded retries in `YandexMusicClient._request_raw` with injectable `sleep`, `now`/clock for HTTP dates, `max_retries` and `retry_base_seconds`:

- `429` and `5xx` responses parse `Retry-After` as non-negative delta seconds or HTTP date relative to current UTC time, capped at 86400 seconds (matching job runtime policy);
- when `Retry-After` is valid, sleep that delay instead of exponential backoff; otherwise use exponential backoff based on `retry_base_seconds`, bounded to max retries;
- network/timeout errors and `5xx` are retried; `429` retries then raises `YandexRateLimitError` with `retry_after`; exhausted `5xx`/network raises `YandexUnavailableError` with optional `retry_after` attribute;
- `401`/`403` raise `YandexAuthError` immediately without retry; `404` and other `4xx` raise `YandexMusicError` without retry;
- `YandexOAuthClient` keeps its existing device polling behavior and safe `slow_down` handling; no interactive polling is added to the API client.

Future sync jobs can read `retry_after` from typed exceptions instead of reimplementing header parsing.

### Security boundaries

- Keep `_SafeRedirectHandler` same-origin HTTPS check and credential rejection on URLs.
- Keep download host suffix allowlist and `https`-only direct URL validation; reject encrypted/DRM streams and only select non-preview MP3 options as today.
- No browser cookies, passwords, hidden web tokens or private API endpoints are used; only documented authorized API operations already used by the product and its public typed endpoints.
- All API paths are built from validated URL-encoded IDs/UIDs; no user-supplied base URLs bypass host validation in production defaults. Custom base URLs remain allowed for local test transports only through constructor arguments.
- Tests inspect requests and assert no token appears outside the expected `Authorization: OAuth ...` header, and no token appears in reprs, log/redaction outputs or exceptions.

## Module structure

Modify `worker/yandex_music_client.py` in focused sections:

- errors and constants;
- HTTP transport/safe redirects;
- token models and token source loading/masking;
- OAuth device flow;
- API client methods and shared response/track normalization helpers;
- typed models at the bottom with imports/exports used by tests.

No new runtime dependency is added. `worker/yandex_playlist_monitor.py` keeps its current imports and methods; only documentation and optional client construction helpers may be updated if needed. Tests live in `worker/test_yandex_music_client.py` and remain local-mock based.

## Error model

- `YandexAuthError`: missing/invalid token source, permissions too broad, 401/403, expired or rejected authorization.
- `YandexRateLimitError(message, retry_after)`: rate limit exhausted after retries; `retry_after` seconds or `None`.
- `YandexUnavailableError(message, retry_after=None)`: network, timeout, 5xx exhausted or rejected download link.
- `YandexRestrictedError`: no permitted non-preview MP3 download option or licensing restriction.
- `YandexProtocolError`: malformed JSON/XML/shape, invalid identifiers/URLs or missing required fields.
- `YandexMusicError`: other API errors and 404.

Error strings must be safe for logs and contain no tokens, client secrets, raw response bodies or host secrets.

## Tests and verification

`worker/test_yandex_music_client.py` using `FakeTransport`/`FakeClock` and anonymous local dict responses:

- account status parsing (top-level and `result.account`), uid validation, login/display name, unavailable/unauthorized responses, token expiry metadata and no token in repr/errors;
- favorite tracks from list, `tracks` and `library.tracks` shapes, uid resolution through account status, order/dedup, enrichment of short entries through batch `/tracks`, unavailable tracks retained, invalid shape;
- `get_tracks` validation, chunking over 100, form field `track-ids`, order/dedup and missing details;
- `get_albums` validation, chunking, form field `album-ids`, order, year/track count parsing and invalid shape;
- token loading from explicit file, env file, direct env token precedence, empty/missing sources, file permission failures and no secret in errors;
- reprs of Token, DeviceCode, OAuth client, Music client and redaction helpers hide fake secrets;
- 429/5xx retry with retry-after seconds and HTTP date, cap 86400, exhaustion error fields, no retry on 401/403/404 and no token leakage;
- existing OAuth, playlist, download options/direct URL/download and monitor tests remain green.

Full verification: `.venv/bin/python -m ruff check .`, `.venv/bin/python -m pytest -q`, `.venv/bin/python -m unittest discover -s worker -p 'test_*.py' -q`, `git diff --check`.

## Documentation

Add `docs/yandex-music-client.md` documenting the typed methods, response shapes, token sources, masking, retry/rate-limit behavior, security boundaries and tests. Update `docs/yandex-playlist-monitor.md`, `docs/architecture.md`, `docs/current-state.md`, `README.md` and `worker/README.md` to reference the shared client contract.

## Decisions left to the implementation plan

- Exact private helper names for normalizing tracks/albums and building response shapes.
- Whether `YandexUnavailableError` stores `retry_after` through an `__init__` parameter or a separate subclass; tests pin the chosen contract.
- Exact text of docstrings and safe error messages.
- Whether monitor construction switches to `load_token` or keeps explicit `--token-file`; existing CLI behavior must remain compatible.
