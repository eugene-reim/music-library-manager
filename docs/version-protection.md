# Version classification and variant protection

The worker classifies recording versions conservatively in English and Russian, builds one canonical version key and protects different versions from automatic deletion or merging.

## Classifier

`classify_version(title)` in `worker/catalog_core.py` returns `base_title`, `version_type` and sorted `flags`.

Version types: `slowed`, `sped_up`, `remix`, `acoustic`, `instrumental`, `live`, `radio_edit`, `extended`, `remaster`, `cover`, `bass_boosted`, `8d` and `other`. Priority chooses `version_type` when several flags are present while all flags are kept.

Unambiguous markers are recognized directly, for example `Remix`, `Slowed`, `Sped Up`, `Nightcore`, `Radio Edit`, `Bass Boosted`, `8D`, `Ремикс`, `Замедленная`, `Ускоренная`, `Радио-версия`. Ambiguous words such as `live`, `acoustic`, `instrumental`, `extended`, `remaster`, `cover`, `концерт`, `акустика` and `ремастер` are recognized only in version context:

- inside brackets or parentheses: `Song (Acoustic)`, `Апрель (акустика)`;
- after a dash: `Song - Live`, `Song - Remastered 2011`;
- next to version words: `Acoustic Version`, `Концертная запись`, `Расширенная версия`;
- or with a trailing year for remaster-style markers.

Normal titles stay `original`: `Live Fast`, `Live Without a System`, `Cover Me`, `Under Cover`, `Acoustic Hearts`, `Extended Family`, `Instrumental Love`, `Концерт для скрипки`, `Акустический дождь`, `Живой город`, `Расширенный горизонт`, `Каверзный случай`, `Ремастер любви`.

Markers in brackets, after ASCII, en or em dashes, next to version words, or with a trailing year at title end are removed from `base_title`; e.g. `Апрель (акустика)` becomes `Апрель`, `REVENGE - Super Slowed` becomes `REVENGE`, `Song Acoustic Version` becomes `Song`, `Песня Расширенная версия` becomes `Песня` and `Song - Live` with any dash becomes `Song`. Normal parenthetical words such as `Song (Alive)` or `Song (Discovery)` are not markers and stay unchanged.

## Version key

`primary_artist_name(metadata)` selects the primary artist from recording artist roles (primary, then featured), else the first named artist, else the first artist parsed from `artist_display`.

`make_version_key(artist_or_metadata, version)` returns:

```text
<normalized base_title>|<normalized primary artist>|<version_type>|<sorted flags joined by comma>
```

Example: `Песня (Акустика, slowed)` by `Artist A, Artist B` gives `песня|artist a|slowed|acoustic,slowed`.

Both `CatalogDB.record_import` and `watch_inbox.py` use the same helper, including work keys, so collision checks agree with stored recording keys.

## Protected variant behavior

- Similar audio with the same version key is handled as a duplicate (`duplicate_acoustic`) without creating a second file; the incoming file is quarantined, never silently deleted.
- Similar audio with a different version key always becomes a review item `review_similar_version`. The existing active file stays active and is never merged or deleted.
- Version-key collision with an active file becomes a review item `review_version_collision`. Both cases store structured `existing` and `incoming` candidates in `review_queue.details_json`, `.reason.json` and import history details:
  - `existing`: file ID, recording ID, path, title, version key/type/flags, duration, SHA256 and quality label;
  - `incoming`: title, artist, album, base title, version key/type/flags, duration, SHA256 and inbox source path;
  - collision review details also keep the metadata match decision.

Existing active files remain `active`; incoming files stay in quarantine until an explicit review decision.

## Tests

- `worker/test_version_classifier.py`: English/Russian variants, base title stripping and normal-title false positives.
- `worker/test_version_key.py`: primary artist selection, key format and stored catalog key consistency.
- `worker/test_watch_inbox_version_protection.py`: similar-audio different-version review, version-collision review with both candidates and unchanged active file.
