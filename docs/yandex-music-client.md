# Yandex Music Client

`worker/yandex_music_client.py` is the shared in-house Yandex Music client. It uses only the Python standard library and authorized Yandex Music APIs, with no dependency on `yandex-music-downloader`. It powers the playlist monitor and the favorites snapshot/diff engine in `worker/yandex_favorites.py` (see [yandex-favorites.md](yandex-favorites.md)) and provides the typed operations needed by future favorites synchronization jobs.

## Typed API

### Authorization state

`YandexMusicClient.get_account_status() -> AccountStatus` calls `GET /account/status` and returns:

- `authenticated`: `True` after a successful response;
- `uid`: positive account user ID required for favorites calls;
- `login` and `display_name`: optional strings;
- `service_available`: from `account.service_available`, then outer `result.service_available`, default `True`;
- `token_expires_at`: expiry timestamp from a `Token` source, or `None` for a plain access token.

Missing/invalid `uid` or malformed account shape raises `YandexProtocolError`. `401`/`403` raises `YandexAuthError`.

### Favorites

`YandexMusicClient.fetch_favorite_tracks(uid: Optional[int] = None) -> List[Track]`:

- resolves `uid` from `get_account_status()` when omitted;
- calls `GET /users/{uid}/likes/tracks` once as the complete favorites list, without pagination parameters;
- accepts the result list, `{"tracks": [...]}` or `{"library": {"tracks": [...]}}` shapes;
- enriches short entries through the batch `/tracks` endpoint, preserves first-seen order, deduplicates by canonical track key and keeps unavailable entries as placeholders.

The favorites snapshot engine consumes this method and stores normalized metadata, hashes and diffs in `sync_run`/`sync_item`; see [yandex-favorites.md](yandex-favorites.md) for snapshot rules, interruption fencing and CLI usage.

### Tracks and albums

`YandexMusicClient.get_tracks(track_ids: Sequence[str]) -> List[Track]` and `get_albums(album_ids: Sequence[str]) -> List[Album]`:

- validate non-empty string sequences with `ValueError`; track IDs accept `<numeric_id>` or `<numeric_id>:<album_id>`, album IDs are positive numeric strings;
- deduplicate while preserving first request order and chunk requests at 100 IDs using `track-ids` and `album-ids` form fields;
- return `Track` (`track_id`, `title`, `artists`, `album`, `album_id`, `duration_ms`, `available`, `isrc`) and `Album` (`album_id`, `title`, `artists`, `year`, `track_count`, `available`) frozen dataclasses;
- return unavailable empty placeholders for requested items absent from the response;
- raise `YandexProtocolError` for malformed responses; a failure in any chunk fails the whole call and never returns partial results.

`Track.track_id` is the canonical key shared with playlist tracks and downloads: `<numeric_id>:<album_id>` when an album ID is known, otherwise `<numeric_id>`.

### Download information

Existing methods remain:

- `get_download_options(track_id)` calls `GET /tracks/{track_id}/download-info`;
- `choose_download_option(options)` selects the highest-bitrate non-preview MP3 option;
- `resolve_direct_url(option)` validates the allowlisted HTTPS host and download signature fields;
- `download_track(track_id)` returns `DownloadPayload` bytes, extension, quality label and source URL.

Only non-preview MP3 options are downloaded. Restrictions raise `YandexRestrictedError`; encrypted, DRM-protected or preview-only content is never bypassed.

## Token sources and masking

`load_token(source=None, *, env=None) -> Token` uses this precedence:

1. explicit `source` token JSON file;
2. `YANDEX_MUSIC_TOKEN_FILE` path;
3. `YANDEX_MUSIC_ACCESS_TOKEN` direct secret value (trimmed);
4. otherwise `YandexAuthError("Yandex Music token source is not configured")`.

Token files keep atomic writes, `0600` permissions and `0700` parent directories; group/world-readable files are rejected on load. `Token.expires_at` and `Token.is_expired(now=None)` expose local expiry metadata.

Tokens and client secrets never appear in `repr`, error messages or logs:

- `Token` and `DeviceCode` hide secret fields from repr;
- `YandexMusicClient` repr shows `token='***'`;
- `YandexOAuthClient` repr masks `client_secret`;
- `mask_secret(value)` returns `***` for non-empty secrets;
- `redact_secrets(text, secrets)` replaces all occurrences, longest first, with `***`.

## Retry and rate limits

`YandexMusicClient` retries network errors, HTTP `429` and `5xx` responses with bounded attempts (`max_retries`, default 2):

- `Retry-After` is parsed as non-negative delta seconds or an HTTP date relative to the injectable clock, capped at 86400 seconds;
- a valid `Retry-After` replaces exponential backoff (`retry_base_seconds * 2**attempt`);
- exhausted `429` raises `YandexRateLimitError` with `.retry_after`;
- exhausted `5xx`/network raises `YandexUnavailableError` with `.retry_after`;
- `401`, `403` and `404` are not retried; auth errors raise `YandexAuthError` without echoing tokens.

Future sync jobs can read `.retry_after` instead of reimplementing header parsing.

## Security boundaries

- All API requests use HTTPS to the configured API base URL; redirects to another host or HTTP are refused.
- Download URLs must be HTTPS on allowlisted Yandex host suffixes without embedded credentials.
- No browser cookies, password collection, private web sessions or access-control bypasses are used.
- Tests use local `FakeTransport`/`FakeClock` doubles and obviously fake tokens such as `token-secret-value`; no real tokens or private response captures are committed.

## Tests

`worker/test_yandex_music_client.py` covers token file/env precedence and permissions, repr/redaction safety, OAuth Device Flow, playlist normalization compatibility, account status shapes, favorites shapes/enrichment/dedup/placeholders, track and album chunking/order/validation, malformed responses, download selection/URL validation and retry/rate-limit behavior with `Retry-After` seconds and HTTP dates. Playlist monitor compatibility remains covered by `worker/test_yandex_playlist.py` and `worker/test_yandex_playlist_cli.py`. Favorites snapshot tests in `worker/test_yandex_favorites.py` use fake clients with typed `Track` objects and mapped client errors.
