# Domain Model

## Core Entities

- `artist`: performer, including a MusicBrainz ID.
- `recording_artist`: relationship between a recording and an artist with role primary/featured/remixer/composer and position.
- `work`: composition or base work independent of a specific version.
- `recording`: a specific version of a recording.
- `release`: album, single, EP, compilation or soundtrack.
- `release_track`: position of a recording in a release, disc and track number.
- `audio_file` (`files`): physical file in the library or its processing queue.
- `source`: download source, link, format and availability evidence without secrets.
- `quality_upgrade`: candidate for replacing a Lossy file with a better version.
- `review_item` (`review_queue`): record requiring a user decision.
- `import_history`: import, error and retry log.
- `manual_overrides`: manual metadata decisions and applied links keyed by file SHA256.
- `sync_run`, `sync_item`: Yandex Music synchronization history and state of missing tracks.

## Operational Entities

These entities are not part of the music domain, but live in the same SQLite database and implement the [API and jobs contract](api-contracts.md).

- `job`: durable background command or worker task with type, state, attempts, lease and idempotency key.
- `job_attempt`: job execution attempt, safe error, start and completion time.
- `job_event`: job state transition log for diagnostics.
- `idempotency_key`: mutating HTTP request key, body hash and stored response.
- `audit_event`: append-only user and system action log without tokens or secrets.

## Ownership and Mutation

- Catalog domain tables are owned by worker for writing. Web/API reads them for queries and does not modify them directly.
- Web/API creates incoming `job`, `idempotency_key` and audit records for user commands.
- Worker claims jobs atomically, updates job state, attempts and events, and modifies the domain catalog and file volumes.
- Read-only deployment settings reported by `GET /api/v1/settings` are projected from environment/deployment configuration, not from a mutable catalog table; secrets never enter the database.
- `audit_event` is append-only. The API does not delete or rewrite audit.
- Only worker modifies `inbox`, `library` and `quarantine` file volumes. External producers write only completed files to `inbox` via a temporary name.
- Only the worker adapter reads the Yandex Music secret; it is not stored in SQLite, returned by API or written to audit.

## Version Invariants

- A recording can have only one active physical copy.
- A version is not determined by title alone: `version_type`, `version_flags`, `version_key`, duration, artist, album and fingerprint are considered.
- `original`, `remix`, `acoustic`, `remaster`, `instrumental`, `live`, `radio_edit`, `extended`, `slowed`, `sped_up` and other variants are never merged automatically.
- A similar Chromaprint or title with a version mismatch sends the record to `review`, never to deletion.
- An exact SHA256 duplicate is not imported.
- An exact acoustic duplicate of the same version creates no second physical copy.
- Manual confirmation preserves selected metadata and the decision reason.
- Quality upgrades preserve `recording`, history and source links.
- Replacing a file moves the old file to `replaced` status with a `replaced_by_file_id` link; direct physical deletion is allowed only with explicit confirmation and transitions the old file to `purged` while preserving history and metadata.

## States of Core Entities

### Review

- `pending`: record awaits a decision.
- `queued`: web/API created the durable command job; worker sets `queued` when it accepts or claims the `review.apply` job and application is pending.
- `resolved`: record imported after confirmation or manual processing.
- `rejected`: user rejected the record; file is not deleted.
- `failed`: decision application failed; reason is stored in history and audit.

Review transitions happen only through worker execution of a `review.apply` job or automatic processing result. API commands carry `revision`/`If-Match`; a repeat with stale state is refused, and a version conflict sends the record to review. If no worker has claimed the command job, the job stays `queued` and review stays `pending`. If worker claims the job and rejects it before transitioning review, review stays `pending` and job records `failed_terminal`. After worker sets `queued`, a later application failure moves review to `failed` with the reason in history and audit.

### File

- `active`: the single active physical copy of the recording.
- `pending_replacement`: validated better file of the same recording/version held in `quarantine/pending-replacement/...` and linked to a quality candidate as `candidate_file_id`; it is not visible in `library` and never becomes active automatically. At most one active `pending_replacement` candidate may exist per quality upgrade, recording and version.
- `replaced`: former active file replaced by a better version, preserved with `replaced_by_file_id`; when deletion was not explicitly confirmed, its retained physical copy lives under `quarantine/replaced/...` and may later be purged only with explicit confirmation.
- `missing`: file absent from the volume, `library.reconcile` required.
- `purged`: former active file, retained `replaced` physical copy or staged `pending_replacement` candidate was explicitly deleted after confirmation, either by `quality.apply` with `delete_old_copy` and confirmation or by `file.purge`; metadata, history and audit are preserved.
- Mutable file state exposes `revision`/`ETag`; explicit file commands such as `purge` require the current value via `If-Match`.

File state transitions:

- `pending_replacement` -> `active` through explicit `quality.apply`.
- `pending_replacement` -> `purged` through explicit `file.purge` discard confirmation; candidate link clears and upgrade returns to `pending`.
- `active` -> `replaced` through `quality.apply` default retention; old copy moves to `quarantine/replaced/...`.
- `active` -> `purged` through `quality.apply` with explicit `delete_old_copy` and confirmation after new active file is verified.
- `replaced` -> `purged` through explicit `file.purge` confirmation.

Automatic deletion of unique versions, the old collection or a Lossy file during quality upgrade is forbidden.

### Job

- `queued`: awaiting execution.
- `running`: claimed by worker with a lease.
- `succeeded`: completed.
- `failed_retryable`: temporary error, retry scheduled after `next_run_at`.
- `failed_terminal`: permanent error or attempts exhausted.
- `cancelled`: cancelled before execution.

Conflicting jobs cannot run in parallel for the same `review_id`, `sync_item_id`, `quality_upgrade_id`, pending replacement candidate, active file, recording or version. Replacement `source.fetch`, `quality.scan`, `quality.apply`, `ingest.process` staging and `file.purge` touching the same upgrade/recording/version share this conflict scope. Worker relies on atomic checks and SQLite unique constraints, not only in-memory locks. A retry after failure must check completed state by `sha256` and entity identifiers.

### Synchronization

- `sync_run`: synchronization run with status, time and counters.
- `sync_item`: result of matching one favorite track: present in library, missing, uncertain match, source unavailable or removed from favorites.
- Removal from favorites is recorded as `removed_from_favorites` and does not change the local file status.
- A missing track can enter `source.fetch` only for a permitted source and only after verifying the file is not already in the catalog.

## Artist Metadata

- Multiple artists are stored through relationships, not by copying files into per-artist folders.
- Track artist and album artist are distinct.
- Compilations may have a separate album artist and compilation flag.
- File tags must be compatible with Navidrome and Music Assistant.

## Paths and Layout

- An album folder groups tracks of one release and year.
- A standalone track without a release is laid out as a single.
- Questionable metadata must not automatically change the path of a unique recording.
- Moving existing files happens only after verification and with path updates in the catalog.
- API and audit use relative logical volume paths, without absolute host paths.

## Quality

Priority:

1. 24-bit Lossless.
2. 16-bit Lossless.
3. MP3 320 kbps.
4. Another available Lossy.

Each file stores codec, bitrate, sample rate, bit depth, duration, SHA256, Chromaprint, source and upgrade status. Transcoding Lossy to Lossless and inflating parameters are forbidden. An upgrade candidate stores a permitted source link when known.

When a validated better file of the same recording/version arrives through `ingest.process`, worker never replaces the active file automatically. It stages the file as `pending_replacement` in `quarantine/pending-replacement/...`, links it to the quality candidate as `candidate_file_id` (candidate status `candidate_ready`) and waits for an explicit `quality.apply` command. At most one active candidate is allowed per quality upgrade, recording and version; a distinct second incoming candidate is quarantined as `replacement_candidate_exists` instead of overwriting `candidate_file_id`. `quality.apply` moves the candidate into `library`, marks the old active file `replaced`, preserves recording/version/history and either retains the old physical copy under `quarantine/replaced/...` or, when deletion is explicitly confirmed, deletes it after the new active file is verified and transitions the old file to `purged`. Retained replaced copies or staged candidates can be removed only through `file.purge` after explicit confirmation, preserving metadata and audit.

## Synchronization

- The local catalog is the source of truth for files.
- Yandex Music favorites are the source of user intent.
- A non-secret `connection_id` identifies the configured Yandex Music token file; a single-account deployment uses a fixed `default` connection ID, and tokens are never stored in catalog tables.
- Matching uses the stable Yandex Music identifier, ISRC, metadata and fingerprint with a confidence level.
- Uncertain matches go to the review queue.
- Removal from favorites does not delete the local file.
- Source errors and restrictions are stored in synchronization history and audit without tokens or secrets.
- The current playlist monitor persists monitoring state in `yandex_playlists`, `yandex_playlist_items`, `yandex_playlist_runs`, `yandex_playlist_changes` and `yandex_playlist_acquisitions`. The target `sync_run`/`sync_item` model maps to these tables during migration without dropping change or acquisition history.
