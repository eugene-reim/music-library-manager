# Yandex Music Playlist Monitor

The playlist monitor polls one or more configured Yandex Music playlists with a user-authorized OAuth Device Flow token. It records playlist changes in the catalog SQLite database and performs one-way acquisition of newly added tracks into `inbox` for the existing import worker. It uses the shared client in `worker/yandex_music_client.py`; see [yandex-music-client.md](yandex-music-client.md) for token sources, masking, retry rules and typed authorization/favorites/track/album methods. For the separate favorites snapshot/diff engine and its CLI, see [yandex-favorites.md](yandex-favorites.md).

## Security and access boundaries

- Use only the account owner's OAuth token and authorized Yandex Music APIs.
- Do not store tokens or OAuth client secrets in git, SQLite, logs, issues or documentation.
- The token file is written atomically with `0600` permissions and contains access and refresh tokens.
- Do not use browser cookies, password collection or access-control bypasses.
- Only non-preview MP3 download options returned by the authorized download-info API are used.
- Preview-only, unavailable, restricted or unsupported tracks are recorded as `restricted` without a file.
- Encrypted `encraw` streams and DRM-protected content are never decrypted or bypassed.
- Rate limits and transient failures are retried with bounded attempts and backoff. Authorization failures pause polling until an explicit `--force` retry after re-authentication.

## Behavior

- Added tracks are checked against the local catalog by conservative exact title, artist and duration matching.
- A unique local match is marked `exists` and is not downloaded.
- Multiple local matches are marked `review` without downloading.
- A missing track is downloaded once into a hidden temporary file, atomically renamed into `inbox`, and recorded with its SHA-256, quality label, source link and relative inbox path.
- Removed tracks are recorded in playlist change history only. Removed tracks never delete or modify local files, catalog records or downloaded copies.
- Re-adding a previously seen track creates a new `added` change event but does not create a second acquisition record.
- A running poll prevents another poll of the same playlist from starting in parallel.

## Catalog schema

Opening a database with the updated worker migrates the schema from version 1 to version 2 without dropping existing tables or data. The monitor adds these tables:

- `yandex_playlists`: monitored playlist configuration and last state.
- `yandex_playlist_items`: latest known playlist items with present/removed state.
- `yandex_playlist_runs`: poll history and counts.
- `yandex_playlist_changes`: added, removed, moved and metadata-changed events.
- `yandex_playlist_acquisitions`: one-way download state and inbox result.

Back up the catalog database before running the migration against a real library.

## Configuration

Environment variables:

- `MUSIC_DATABASE_DIR`: database directory, default `/music/database`.
- `MUSIC_DATABASE_FILE`: optional explicit path to `catalog.sqlite3`.
- `MUSIC_INBOX`: completed download destination, default `/music/inbox`.
- `YANDEX_MUSIC_TOKEN_FILE`: external token JSON file path.
- `YANDEX_OAUTH_CLIENT_ID`: OAuth application client ID.
- `YANDEX_OAUTH_CLIENT_SECRET`: optional OAuth application client secret from an external secret source.
- `YANDEX_PLAYLIST_UUID`: default playlist UUID for `register` and `once`.
- `YANDEX_POLL_INTERVAL_SECONDS`: default poll interval, default `3600`.

## Commands

Run from the repository root or from the worker directory. Keep credentials in environment variables or a secret file mounted only into the worker.

```sh
python3 worker/yandex_playlist_monitor.py init-auth \
  --token-file /run/secrets/yandex-music-token.json \
  --client-id "$YANDEX_OAUTH_CLIENT_ID"

python3 worker/yandex_playlist_monitor.py register \
  --playlist-uuid "$YANDEX_PLAYLIST_UUID" \
  --poll-interval 3600

python3 worker/yandex_playlist_monitor.py once \
  --playlist-uuid "$YANDEX_PLAYLIST_UUID" \
  --token-file /run/secrets/yandex-music-token.json

python3 worker/yandex_playlist_monitor.py run \
  --token-file /run/secrets/yandex-music-token.json
```

`init-auth` prints the Yandex verification URL and one-time user code, then saves the returned token file. Never paste the token or client secret into chat, issues or logs.

## Limits and follow-up

The monitor is a standalone worker module in this stage. It places complete files into `inbox`; the existing catalog watcher still performs audio validation, fingerprinting, metadata matching, duplicate review and library import. Scheduling it as a product service in the existing `media` Compose project is tracked separately and must not run on the homelab server without an approved deployment plan.

The favorites snapshot/diff engine is also standalone in this stage. Favorites matching (#17), missing-track acquisition (#18) and API/job scheduler integration (#19) are not implemented yet; see [yandex-favorites.md](yandex-favorites.md).
