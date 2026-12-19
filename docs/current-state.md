# Current State

## What already exists

- A running Docker service `music-catalog` in the `media` Compose project.
- File intake through `/home/eugene/Music/inbox`.
- FFprobe validation and full FFmpeg decoding with `-xerror`.
- SHA256, Chromaprint through `fpcalc`, version classification and unique recording protection.
- Exact and acoustic duplicate checks.
- Conservative MusicBrainz matching and a manual `metadata_review` queue.
- Import through Beets and clean tag writing through Mutagen.
- A separate catalog SQLite database at `/home/eugene/Music/database/catalog.sqlite3`.
- An administrative CLI for listing, approving, rejecting and requeueing records.
- Batch bulk import through `bulk_import.py` and `run_bulk_all.py`.

## Where runtime data lives

Runtime data is not part of the repository and stays outside git:

- SQLite catalog database.
- Beets configuration and database.
- Queue, reports, backups and logs.
- Audio files in `inbox`, `library` and `quarantine`.

The repository contains only source code, tests and documentation. At repository creation time, bulk import was still running, so its runtime scripts and logs were not moved or stopped.

## Known limitations of the current worker

- Only strict MusicBrainz matches are accepted automatically.
- Records with incomplete tags require manual review.
- Similar versions and collisions remain in the review queue.
- New cover art is not downloaded from the internet yet.
- The web interface, API and Yandex Music synchronization are not implemented yet.
- The current SQLite schema is a foundation for migration to the new model, not the final product schema.

## Immediate goal

Prepare the repository, architecture baseline and GitHub Project. Product implementation starts after the foundation stage.
