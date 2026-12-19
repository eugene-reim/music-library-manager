# Product Vision

## Problem

A home music library requires manual metadata validation, version control, duplicate detection, quality tracking and reconciliation with Yandex Music favorites. Disconnected scripts have already done much of the recovery work, but an operator needs one modern tool.

## Goal

Create a local Docker service that combines cataloging, metadata validation, favorites synchronization and a clear web interface without destroying the existing library or merging unique recording versions.

## User scenarios

1. A new track or album arrives in `Music/inbox`.
2. The service checks decoding, format, SHA256, Chromaprint and metadata.
3. The service identifies the version, checks duplicates and either imports the recording or places it in the review queue.
4. In the web interface the user sees a questionable import card, corrects metadata and approves or rejects the record.
5. The user sees library composition, quality, Lossy candidates and synchronization state in cards and charts.
6. The service compares Yandex Music favorites with the local library and shows missing tracks.
7. Missing tracks are downloaded through permitted methods into `inbox` and go through the same pipeline.
8. The user opens the quality upgrade candidate list and follows the download source link.
9. A better version appears. The service validates it and preserves the link to the existing recording.

## Quality requirements

- Original 24-bit Lossless.
- Original 16-bit Lossless.
- MP3 320 kbps.
- Other Lossy versions when no better source exists.
- Transcoding Lossy into Lossless is forbidden.
- Similar recordings are not merged automatically: original, remix, acoustic, remaster, instrumental, live, radio edit, extended, slowed, sped-up and other versions are tracked separately.
- Unique versions and the old collection are not deleted without an explicit user decision.

## Yandex Music

- Use user authorization and permitted APIs.
- Never expose tokens in the interface, logs or issues.
- Do not bypass access restrictions.
- Do not depend on a third-party downloader: use a minimal in-house implementation of the required operations.
- Removal from favorites is not a command to delete a local file.

## Non-goals

- A public streaming service.
- A replacement for Navidrome or Music Assistant.
- Bulk library deletion.
- Automatic merging of questionable versions.
- Bypassing DRM, paid access or licensing restrictions.
- Storing secrets or music files in git.
