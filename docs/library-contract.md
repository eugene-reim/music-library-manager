# Library path and tag contract

The new worker owns the library layout and embedded tags directly. Beets is no longer part of the new worker runtime, image or dependencies; see [ADR 0004](decisions/0004-library-path-and-tag-contract.md).

## Path rules

`worker/library_contract.py` builds canonical relative paths under the `library` volume:

| Case | Path |
| --- | --- |
| Album | `<albumartist>/<year> - <album>/<track> <title>.<ext>` |
| Compilation | `Compilations/<year> - <album>/<track> <title>.<ext>` |
| Singleton without album | `<artist>/<title>.<ext>` |

- `compilation` is true when MusicBrainz marks the release group as a compilation or when the album artist is `Various Artists`.
- A missing year becomes `0000`; a missing or zero track number becomes `01` and is formatted with at least two digits.
- Folder and file components are normalized to NFC, forbidden filesystem characters are replaced with `_`, whitespace is collapsed, components are truncated to a UTF-8 byte budget and leading/trailing dots and spaces are removed. Fallbacks are `Unknown Artist`, `Unknown Album` and `Untitled`.
- Paths must stay relative, use forward slashes, contain no empty `.` or `..` segments and cannot escape the library root, including through symlinked library subdirectories. `validate_library_path` also checks that a path matches the contract for its metadata.
- Multi-artist tracks use only the primary or album artist in the path. All artists remain in the artist tag and catalog relations, so one recording is never duplicated per artist.
- A quality upgrade preserves the existing folder and filename stem; `replacement_library_path` changes only the extension when the new format differs.

The layouts match the previous Beets templates, so an existing library remains readable by Navidrome and Music Assistant after cutover.

## Tag rules

`worker/tag_writer.py` writes tags for MP3, FLAC, M4A, OGG and Opus (and keeps WAV/AIFF support):

| Field | ID3v2 | Vorbis/FLAC/Opus | MP4 |
| --- | --- | --- | --- |
| Title | `TIT2` | `title` | `©nam` |
| Artists | `TPE1` | `artist` | `©ART` |
| Album | `TALB` | `album` | `©alb` |
| Album artist | `TPE2` | `albumartist` | `aART` |
| Track number | `TRCK` | `tracknumber` | `trkn` |
| Disc number | `TPOS` | `discnumber` | `disk` |
| Release date | `TDRC` | `date` | `©day` |
| Compilation | `TCMP` | `compilation` | `cpil` |
| MusicBrainz recording | `TXXX:MusicBrainz Track Id` | `musicbrainz_trackid` | freeform `MusicBrainz Track Id` |
| MusicBrainz release | `TXXX:MusicBrainz Album Id` | `musicbrainz_albumid` | freeform `MusicBrainz Album Id` |
| MusicBrainz release group | `TXXX:MusicBrainz Release Group Id` | `musicbrainz_releasegroupid` | freeform `MusicBrainz Release Group Id` |

- Empty, blank and zero values are never written; stale managed fields, zero track/disc numbers and zero dates (`0000`, `0000-00-00`, `0`) are removed.
- Compilation is written only when the shared `is_compilation` rule is true (boolean true, explicit true strings, or album artist `Various Artists`), using `1` for ID3 and Vorbis and `cpil` for MP4.
- Embedded cover art (`APIC`, Vorbis/FLAC pictures, MP4 `covr`) and unrelated tags are preserved.
- The writer does not download covers; cover downloads remain a separate feature.

## Import behavior

`worker/library_import.py` performs the library import:

1. Validate the source file and build the canonical relative path from metadata and source extension.
2. Write tags to the source file with Mutagen. If tag writing fails, the importer leaves the source untouched and the worker then moves it to `quarantine/import_failed/`.
3. Choose the canonical destination. If that file already exists, choose a deterministic suffix `<stem>-<sha256-prefix>.<ext>` (and `-2`, `-3` on further collisions) so no existing library file is overwritten.
4. Move with `worker/file_ops.py: safe_move`. Same-filesystem moves use an atomic hard link without replacement followed by source unlink. Cross-filesystem moves copy to an exclusive hidden temporary file, fsync it, link it to the destination without replacement, remove the temporary file and unlink the source. A failed source unlink removes the newly installed destination before raising.
5. Verify that the destination stays inside the library root.

Failures leave either the original source or a complete destination, never a partial file or overwritten track. The catalog stores the canonical relative path and recalculates SHA256 after tagging.

## Compatibility and migration

- The new worker and the legacy `music-catalog` service must not write to the same volumes at the same time. Stop the legacy service before starting the new worker, following the ownership and backup steps in [deployment.md](deployment.md).
- Existing Beets configuration and `library.db` on the host can remain for the legacy service and rollback; the new worker ignores them and does not require their presence.
- Existing library files indexed by `seed_library` keep their current paths and tags; new imports use the canonical contract.
- Navidrome and Music Assistant read the library volume read-only and receive standard tags and folder structure.

## Tests

- `worker/test_library_contract.py`: album, compilation and singleton paths, fallbacks, sanitization, traversal rejection, multi-artist paths and replacement path stability.
- `worker/test_tag_writer.py`: all supported formats, compilation flag, empty/stale cleanup, zero dates, MusicBrainz mappings and cover/unrelated tag preservation using real Mutagen round-trips.
- `worker/test_library_import.py`: tag-before-move, canonical destination, no overwrite, failure safety, cross-device copy cleanup and root escape guard.
- `worker/test_watch_inbox_metadata.py`, `worker/test_watch_inbox_version_protection.py`: pipeline integration with the in-house importer.
