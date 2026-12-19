# Project working rules

## Purpose

This repository develops a local assistant service for a music library: cataloging, metadata validation, quality control, Yandex Music favorites synchronization and a web interface.

## Required rules

- GitHub Issues and the GitHub Project are the source of truth for tasks and statuses.
- Do not commit music, SQLite databases, backups, logs, tokens, cookies or user reports.
- Do not print tokens or secret contents to logs, the interface, issues or pull requests.
- Do not bypass authentication, access limits or DRM. Use only permitted sources and authorized APIs.
- Do not delete unique recording versions or the old collection without explicit user confirmation.
- Keep one physical copy of a recording unless the user explicitly chooses otherwise.
- Do not treat similar titles, artists or fingerprints as sufficient grounds to delete a version.
- Do not transcode Lossy to Lossless or inflate bit depth or sample rate.
- Keep original, remix, acoustic, remaster, instrumental, live, radio edit, extended, slowed, sped-up and other versions as separate entities.
- Removing a track from Yandex Music favorites does not delete the local file.
- Product Docker services join the existing `media` Compose project; new independent stacks are not created.
- Catalog schema changes require a migration and verification against the existing database.
- Create backups before significant data changes.

## Communication and documentation

- Communicate with the user in Russian in chat.
- Write the repository README, documentation, code comments and commits in English.
- Do not use emojis in code or documentation.
- Do not use em dashes or en dashes; use a plain hyphen.

## Verification before completion

- Run relevant tests and checks.
- For interface or API changes, verify the main user scenario.
- Do not claim completion without an actual verification result.
