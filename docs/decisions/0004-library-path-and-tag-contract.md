# ADR 0004: Library path and tag contract without Beets

## Status

Accepted. Supersedes the Beets tagging and file movement choice in ADR 0001 for the new worker.

## Context

The catalog worker used Beets to move imported files into the music library and to derive destination paths from its own configuration. Autotagging and tag writing were disabled in that configuration, while the product already wrote tags through Mutagen and kept its own catalog, duplicate checks, MusicBrainz decisions, version classification and history. Beets therefore added a separate database and an external configuration contract without owning metadata decisions.

The library must stay compatible with Navidrome and Music Assistant, keep unique versions as separate files, avoid overwriting existing library files and preserve embedded covers and unrelated tags.

## Decision

- The new worker owns library paths through `worker/library_contract.py` and no longer depends on Beets, its configuration or its `library.db`.
- Albums use one release folder grouped by album artist, year and album: `<albumartist>/<year> - <album>/<track> <title>.<ext>`.
- Compilations use `Compilations/<year> - <album>/<track> <title>.<ext>`, including releases flagged as compilations or credited to `Various Artists`.
- Singletons without an album use `<artist>/<title>.<ext>`.
- Multi-artist metadata keeps all artists in tags and catalog relations; paths use only the primary or album artist and never duplicate files per artist.
- `worker/library_import.py` writes tags through Mutagen before moving the file, chooses canonical paths, never overwrites an existing library file and uses the shared no-replace safe move.
- Quality upgrades keep the existing folder and filename stem and change only the extension when a lossless replacement is applied.
- The legacy `music-catalog` service and its Beets configuration remain on the host until a separately approved cutover. The new worker does not read or write Beets state.

## Consequences

- The worker image and dependencies contain no Beets package, binary or configuration variables.
- Path and tag behavior is deterministic, covered by tests and shared with the catalog contract.
- The old `music-catalog` service must be stopped before the new worker starts on the same volumes, as documented in `docs/deployment.md`.
- Existing paths produced by the legacy Beets templates remain compatible because the contract follows the same album, compilation and singleton layouts.
- ADR 0001 remains valid for the rest of the technology baseline.
