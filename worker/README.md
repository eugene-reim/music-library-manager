# music-catalog

The service belongs to the existing Compose project `media` at `/opt/docker/media/compose.yml`. No separate Compose stack is created.

## Pipeline

1. `inbox` waits for a file to stabilize.
2. FFprobe and full FFmpeg decoding with `-xerror` validate the file.
3. `fpcalc` creates Chromaprint, and SHA256 identifies the exact file.
4. The classifier detects the version: original, remix, acoustic, slowed, sped_up, live, radio_edit, extended, remaster and other flags.
5. Exact and acoustic duplicates are checked.
6. MusicBrainz searches for an exact match by title, artist and duration. Ambiguity, no match or a similar version sends the file to review.
7. Tags are written through Mutagen: artist, title, album, album artist, numbers, date, compilation and MusicBrainz IDs.
8. An exact match is moved into `library` through the in-house safe importer without overwriting existing files.
9. The file, recording, artists, version, release, quality and history are stored in the separate catalog database.

## Locations

- Compose service: `music-catalog` in the `media` project.
- Catalog database: `/home/eugene/Music/database/catalog.sqlite3`.
- Scripts: `/opt/docker/media/music-catalog/scripts/`.
- Music volumes: only `inbox`, `library`, `quarantine` and `database`.

## Main catalog tables

- `artists`, `recording_artists`: artists and their roles.
- `works`: works independent of a specific version.
- `recordings`: versions with `version_type`, `version_flags`, `version_key`, MBID and ISRC.
- `releases`, `release_tracks`: albums, compilations and track numbers.
- `files`: physical files, SHA256, Chromaprint, format and quality.
- `sources`: download sources.
- `quality_upgrades`: queue of Lossy recording upgrades.
- `review_queue`: records requiring review.
- `import_history`: operation history.

## Commands

```sh
docker compose -f /opt/docker/media/compose.yml ps music-catalog
docker logs --tail 50 music-catalog
docker compose -f /opt/docker/media/compose.yml restart music-catalog
docker exec music-catalog /lsiopy/bin/python3 /scripts/watch_inbox.py --list-review
```

Check the catalog database:

```sh
sqlite3 -readonly /home/eugene/Music/database/catalog.sqlite3 \
  "SELECT r.title, r.version_type, r.musicbrainz_id, f.path, f.quality_label
   FROM files f JOIN recordings r ON r.id=f.recording_id;"
```

## Manual review

```sh
docker exec music-catalog /lsiopy/bin/python3 /scripts/catalog_admin.py list
docker exec music-catalog /lsiopy/bin/python3 /scripts/catalog_admin.py show 1
docker exec music-catalog /lsiopy/bin/python3 /scripts/catalog_admin.py approve 1 \
  --artist "Artist" --title "Title"
docker exec music-catalog /lsiopy/bin/python3 /scripts/catalog_admin.py reject 1 \
  --note "duplicate or unwanted version"
docker exec music-catalog /lsiopy/bin/python3 /scripts/catalog_admin.py requeue 1
```

`approve` stores manual metadata in `manual_overrides`, returns the file from quarantine to `inbox`, and the watcher imports it without querying MusicBrainz. `reject` does not delete the file; it only closes the queue record. `requeue` returns the record to automatic processing without manual metadata.

For releases, the path is `<albumartist>/<year> - <album>/<track> <title>` so tracks from one album land in one folder even when imported one by one. Compilations use `Compilations/<year> - <album>/<track> <title>`. A track without a release is imported as a single in `<artist>/<title>`. See [library-contract.md](../docs/library-contract.md) for the full path and tag rules.

## Quarantine reasons

- `decode_failed`, `fingerprint_failed`, `missing_metadata`;
- `duplicate_exact`, `duplicate_acoustic`;
- `review_similar_version`, `review_possible_duplicate`, `review_version_collision`;
- `metadata_review`, `import_failed`, `internal_error`.

All questionable files remain in `quarantine/<reason>/` with a `.reason.json` file and a `review_queue` record.

## Current limitations

- Only an unambiguous exact MusicBrainz match is accepted automatically.
- Compilation releases are not selected as the primary album; such a track is imported as a single.
- Cover art is not downloaded automatically yet.
- There is no dedicated web review interface; `catalog_admin.py` and the `review_queue` table are used.
- Existing `library` files are indexed on first launch without MusicBrainz requests.

## Rollback

Backups of Compose and the previous service version:

- `/opt/docker/media/compose.yml.bak-20261219-music-catalog-v1`
- `/opt/docker/media/music-catalog.backup-v1-20261219/`
