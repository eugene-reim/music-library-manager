"""catalog schema v2 domain and sync entities

Revision ID: 0002_catalog_v2
Revises: 0001_initial
Create Date: 2026-12-19 00:00:00 UTC

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0002_catalog_v2"
down_revision: Union[str, None] = "0001_initial"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


DOMAIN_TABLES = (
    "works",
    "recordings",
    "recording_artists",
    "releases",
    "release_tracks",
    "files",
    "quality_upgrades",
    "sync_run",
    "sync_item",
    "sources",
    "review_queue",
    "import_history",
    "manual_overrides",
)

TARGET_TABLE_SQL = {
    "works": """
        CREATE TABLE IF NOT EXISTS works (
            id INTEGER PRIMARY KEY,
            work_key TEXT NOT NULL UNIQUE,
            canonical_title TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """,
    "recordings": """
        CREATE TABLE IF NOT EXISTS recordings (
            id INTEGER PRIMARY KEY,
            work_id INTEGER NOT NULL REFERENCES works(id),
            title TEXT NOT NULL,
            base_title TEXT NOT NULL,
            version_type TEXT NOT NULL,
            version_flags TEXT NOT NULL DEFAULT '[]',
            version_key TEXT NOT NULL,
            musicbrainz_id TEXT,
            isrc TEXT,
            duration REAL,
            confidence TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """,
    "recording_artists": """
        CREATE TABLE IF NOT EXISTS recording_artists (
            recording_id INTEGER NOT NULL REFERENCES recordings(id) ON DELETE CASCADE,
            artist_id INTEGER NOT NULL REFERENCES artists(id),
            role TEXT NOT NULL,
            position INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(recording_id, artist_id, role)
        )
    """,
    "releases": """
        CREATE TABLE IF NOT EXISTS releases (
            id INTEGER PRIMARY KEY,
            musicbrainz_id TEXT,
            title TEXT NOT NULL,
            release_type TEXT,
            release_date TEXT,
            compilation INTEGER NOT NULL DEFAULT 0,
            album_artist_id INTEGER REFERENCES artists(id),
            created_at TEXT NOT NULL
        )
    """,
    "release_tracks": """
        CREATE TABLE IF NOT EXISTS release_tracks (
            release_id INTEGER NOT NULL REFERENCES releases(id) ON DELETE CASCADE,
            recording_id INTEGER NOT NULL REFERENCES recordings(id),
            disc_number INTEGER NOT NULL DEFAULT 1,
            track_number INTEGER,
            title TEXT NOT NULL,
            duration REAL,
            PRIMARY KEY(release_id, disc_number, track_number)
        )
    """,
    "files": """
        CREATE TABLE IF NOT EXISTS files (
            id INTEGER PRIMARY KEY,
            recording_id INTEGER NOT NULL REFERENCES recordings(id),
            release_id INTEGER REFERENCES releases(id),
            path TEXT NOT NULL UNIQUE,
            source_path TEXT,
            sha256 TEXT NOT NULL UNIQUE,
            fingerprint BLOB NOT NULL,
            fingerprint_algorithm INTEGER NOT NULL DEFAULT 2,
            codec TEXT NOT NULL,
            bitrate INTEGER,
            sample_rate INTEGER,
            bit_depth INTEGER,
            duration REAL NOT NULL,
            quality_rank INTEGER NOT NULL,
            lossless INTEGER NOT NULL,
            quality_label TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'active',
            source_type TEXT,
            source_url TEXT,
            imported_at TEXT NOT NULL,
            replaced_by_file_id INTEGER REFERENCES files(id),
            revision INTEGER NOT NULL DEFAULT 1
        )
    """,
    "quality_upgrades": """
        CREATE TABLE IF NOT EXISTS quality_upgrades (
            id INTEGER PRIMARY KEY,
            recording_id INTEGER NOT NULL REFERENCES recordings(id),
            current_file_id INTEGER NOT NULL REFERENCES files(id),
            desired_rank INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            note TEXT,
            created_at TEXT NOT NULL,
            candidate_file_id INTEGER REFERENCES files(id),
            revision INTEGER NOT NULL DEFAULT 1,
            UNIQUE(recording_id, current_file_id)
        )
    """,
    "sync_run": """
        CREATE TABLE IF NOT EXISTS sync_run (
            id TEXT PRIMARY KEY NOT NULL,
            connection_id TEXT NOT NULL DEFAULT 'default',
            playlist_uuid TEXT,
            status TEXT NOT NULL CHECK (status IN ('running', 'succeeded', 'failed', 'cancelled')),
            started_at TEXT NOT NULL,
            heartbeat_at TEXT,
            finished_at TEXT,
            added_count INTEGER NOT NULL DEFAULT 0,
            removed_count INTEGER NOT NULL DEFAULT 0,
            moved_count INTEGER NOT NULL DEFAULT 0,
            matched_count INTEGER NOT NULL DEFAULT 0,
            missing_count INTEGER NOT NULL DEFAULT 0,
            uncertain_count INTEGER NOT NULL DEFAULT 0,
            error_code TEXT,
            error_summary TEXT,
            snapshot_hash TEXT,
            legacy_playlist_run_id INTEGER,
            created_at TEXT NOT NULL
        )
    """,
    "sync_item": """
        CREATE TABLE IF NOT EXISTS sync_item (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT REFERENCES sync_run(id) ON DELETE CASCADE,
            connection_id TEXT NOT NULL DEFAULT 'default',
            playlist_uuid TEXT,
            track_id TEXT NOT NULL,
            recording_id INTEGER REFERENCES recordings(id) ON DELETE SET NULL,
            file_id INTEGER REFERENCES files(id) ON DELETE SET NULL,
            status TEXT NOT NULL CHECK (
                status IN ('present', 'missing', 'uncertain_match', 'source_unavailable', 'removed_from_favorites')
            ),
            title TEXT,
            artists_json TEXT NOT NULL DEFAULT '[]',
            album TEXT,
            duration_ms INTEGER,
            album_id TEXT,
            isrc TEXT,
            position INTEGER,
            available INTEGER NOT NULL DEFAULT 1,
            first_seen_at TEXT,
            last_seen_at TEXT,
            removed_at TEXT,
            metadata_hash TEXT,
            legacy_playlist_id INTEGER,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            CHECK (run_id IS NOT NULL OR playlist_uuid IS NOT NULL)
        )
    """,
    "sources": """
        CREATE TABLE IF NOT EXISTS sources (
            id INTEGER PRIMARY KEY,
            file_id INTEGER REFERENCES files(id) ON DELETE CASCADE,
            quality_upgrade_id INTEGER REFERENCES quality_upgrades(id) ON DELETE CASCADE,
            sync_item_id INTEGER REFERENCES sync_item(id) ON DELETE CASCADE,
            url TEXT,
            kind TEXT,
            provider TEXT,
            format TEXT,
            quality_label TEXT,
            availability TEXT,
            evidence_json TEXT NOT NULL DEFAULT '{}',
            notes TEXT,
            created_at TEXT NOT NULL,
            CHECK (file_id IS NOT NULL OR quality_upgrade_id IS NOT NULL OR sync_item_id IS NOT NULL)
        )
    """,
    "review_queue": """
        CREATE TABLE IF NOT EXISTS review_queue (
            id INTEGER PRIMARY KEY,
            inbox_path TEXT,
            quarantined_path TEXT,
            sha256 TEXT,
            title TEXT,
            artist TEXT,
            album TEXT,
            reason TEXT NOT NULL,
            details_json TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL,
            resolved_at TEXT,
            resolution_note TEXT,
            revision INTEGER NOT NULL DEFAULT 1
        )
    """,
    "import_history": """
        CREATE TABLE IF NOT EXISTS import_history (
            id INTEGER PRIMARY KEY,
            inbox_path TEXT,
            quarantined_path TEXT,
            sha256 TEXT,
            outcome TEXT NOT NULL,
            recording_id INTEGER,
            file_id INTEGER,
            review_id INTEGER,
            note TEXT,
            created_at TEXT NOT NULL
        )
    """,
    "manual_overrides": """
        CREATE TABLE IF NOT EXISTS manual_overrides (
            sha256 TEXT PRIMARY KEY,
            review_id INTEGER,
            metadata_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            applied_at TEXT,
            applied_file_id INTEGER
        )
    """,
}

INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_recordings_work ON recordings(work_id)",
    "CREATE INDEX IF NOT EXISTS idx_recordings_version ON recordings(version_key)",
    "CREATE INDEX IF NOT EXISTS idx_releases_mbid ON releases(musicbrainz_id)",
    "CREATE INDEX IF NOT EXISTS idx_files_recording ON files(recording_id)",
    "CREATE INDEX IF NOT EXISTS idx_files_status ON files(status)",
    "CREATE INDEX IF NOT EXISTS idx_sources_file ON sources(file_id)",
    "CREATE INDEX IF NOT EXISTS idx_sources_quality_upgrade ON sources(quality_upgrade_id)",
    "CREATE INDEX IF NOT EXISTS idx_sources_sync_item ON sources(sync_item_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_quality_upgrades_candidate_file "
    "ON quality_upgrades(candidate_file_id) WHERE candidate_file_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_sync_run_started_at ON sync_run(started_at)",
    "CREATE INDEX IF NOT EXISTS idx_sync_item_run_status ON sync_item(run_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_sync_item_status ON sync_item(status)",
    "CREATE INDEX IF NOT EXISTS idx_sync_item_recording ON sync_item(recording_id)",
    "CREATE INDEX IF NOT EXISTS idx_sync_item_file ON sync_item(file_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_sync_run_legacy_playlist_run "
    "ON sync_run(legacy_playlist_run_id) WHERE legacy_playlist_run_id IS NOT NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_sync_item_legacy_snapshot "
    "ON sync_item(playlist_uuid, track_id) WHERE run_id IS NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_sync_item_run_track "
    "ON sync_item(run_id, track_id) WHERE run_id IS NOT NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_files_one_active_per_recording "
    "ON files(recording_id) WHERE status = 'active'",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_files_one_pending_replacement_per_recording "
    "ON files(recording_id) WHERE status = 'pending_replacement'",
)

V2_INDEX_NAMES = (
    "uq_quality_upgrades_candidate_file",
    "idx_sync_run_started_at",
    "idx_sync_item_run_status",
    "idx_sync_item_status",
    "idx_sync_item_recording",
    "idx_sync_item_file",
    "uq_sync_run_legacy_playlist_run",
    "uq_sync_item_legacy_snapshot",
    "uq_sync_item_run_track",
    "uq_files_one_active_per_recording",
    "uq_files_one_pending_replacement_per_recording",
)


def _inspector():
    return sa.inspect(op.get_bind())


def _tables() -> set[str]:
    return set(_inspector().get_table_names())


def _columns(table: str) -> set[str]:
    if table not in _tables():
        return set()
    return {column["name"] for column in _inspector().get_columns(table)}


def _add_column_if_missing(table: str, column: str, ddl: str) -> None:
    if column not in _columns(table):
        op.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")


def _check_no_duplicate_status(status: str) -> None:
    if "files" not in _tables() or "status" not in _columns("files"):
        return
    bind = op.get_bind()
    row = bind.execute(
        sa.text(
            "SELECT recording_id, COUNT(*) AS total FROM files "
            "WHERE status = :status GROUP BY recording_id HAVING COUNT(*) > 1 "
            "ORDER BY recording_id LIMIT 1"
        ),
        {"status": status},
    ).first()
    if row is not None:
        label = "active files" if status == "active" else f"{status} files"
        raise RuntimeError(
            f"multiple {label} found for recording_id {row[0]} (count {row[1]}); "
            "resolve duplicates before migrating to catalog schema v2"
        )


def _rebuild_sources_for_v2() -> None:
    tables = _tables()
    if "sources" not in tables:
        op.execute(TARGET_TABLE_SQL["sources"])
        return
    columns = _columns("sources")
    if {"quality_upgrade_id", "sync_item_id", "evidence_json"}.issubset(columns):
        return
    op.execute("ALTER TABLE sources RENAME TO sources_legacy")
    op.execute(TARGET_TABLE_SQL["sources"])
    copy_columns = ["id", "file_id", "quality_upgrade_id", "url", "kind", "notes", "created_at"]
    existing = [column for column in copy_columns if column in columns]
    column_list = ", ".join(existing)
    op.execute(f"INSERT INTO sources ({column_list}) SELECT {column_list} FROM sources_legacy")
    op.execute("DROP TABLE sources_legacy")


def upgrade() -> None:
    _check_no_duplicate_status("active")
    _check_no_duplicate_status("pending_replacement")

    tables = _tables()
    for table in DOMAIN_TABLES:
        if table == "sources":
            continue
        if table not in tables:
            op.execute(TARGET_TABLE_SQL[table])

    _add_column_if_missing("files", "revision", "revision INTEGER NOT NULL DEFAULT 1")
    _add_column_if_missing("review_queue", "revision", "revision INTEGER NOT NULL DEFAULT 1")
    _add_column_if_missing("quality_upgrades", "candidate_file_id", "candidate_file_id INTEGER REFERENCES files(id)")
    _add_column_if_missing("quality_upgrades", "revision", "revision INTEGER NOT NULL DEFAULT 1")

    _rebuild_sources_for_v2()

    for statement in INDEX_SQL:
        op.execute(statement)

    _migrate_legacy_sync_data()


def _migrate_legacy_sync_data() -> None:
    tables = _tables()
    if {"yandex_playlist_runs", "yandex_playlists"}.issubset(tables):
        op.execute(
            """
            INSERT OR IGNORE INTO sync_run (
                id, connection_id, playlist_uuid, status, started_at, heartbeat_at,
                finished_at, added_count, removed_count, moved_count, matched_count,
                missing_count, uncertain_count, error_code, error_summary, snapshot_hash,
                legacy_playlist_run_id, created_at
            )
            SELECT
                'legacy-playlist-run-' || r.id,
                'default',
                p.playlist_uuid,
                CASE
                    WHEN r.status IN ('running', 'succeeded', 'failed', 'cancelled') THEN r.status
                    ELSE 'failed'
                END,
                r.started_at,
                r.heartbeat_at,
                r.finished_at,
                COALESCE(r.added_count, 0),
                COALESCE(r.removed_count, 0),
                COALESCE(r.moved_count, 0),
                0, 0, 0,
                r.error_code,
                r.error_summary,
                r.snapshot_hash,
                r.id,
                COALESCE(r.started_at, '')
            FROM yandex_playlist_runs r
            LEFT JOIN yandex_playlists p ON p.id = r.playlist_id
            """
        )

    if {"yandex_playlist_items", "yandex_playlists"}.issubset(tables):
        has_acquisitions = "yandex_playlist_acquisitions" in tables
        acquisition_join = (
            "LEFT JOIN yandex_playlist_acquisitions a "
            "ON a.playlist_id = i.playlist_id AND a.track_id = i.track_id"
            if has_acquisitions
            else ""
        )
        acquisition_status = "a.status" if has_acquisitions else "NULL"
        op.execute(
            f"""
            INSERT OR IGNORE INTO sync_item (
                connection_id, playlist_uuid, track_id, status, title, artists_json,
                album, duration_ms, album_id, isrc, position, available,
                first_seen_at, last_seen_at, removed_at, metadata_hash,
                legacy_playlist_id, created_at, updated_at
            )
            SELECT
                'default',
                p.playlist_uuid,
                i.track_id,
                CASE
                    WHEN i.present = 0 OR i.removed_at IS NOT NULL THEN 'removed_from_favorites'
                    WHEN i.available = 0 THEN 'source_unavailable'
                    WHEN {acquisition_status} = 'review' THEN 'uncertain_match'
                    WHEN {acquisition_status} IN ('exists', 'downloaded') THEN 'present'
                    WHEN {acquisition_status} = 'restricted' THEN 'source_unavailable'
                    ELSE 'missing'
                END,
                i.title,
                COALESCE(i.artists_json, '[]'),
                i.album,
                i.duration_ms,
                i.album_id,
                i.isrc,
                i.position,
                COALESCE(i.available, 1),
                i.first_seen_at,
                i.last_seen_at,
                i.removed_at,
                i.metadata_hash,
                i.playlist_id,
                COALESCE(i.first_seen_at, ''),
                i.last_seen_at
            FROM yandex_playlist_items i
            JOIN yandex_playlists p ON p.id = i.playlist_id
            {acquisition_join}
            """
        )


def downgrade() -> None:
    tables = _tables()
    worker_catalog = "schema_meta" in tables

    if worker_catalog and "sources" in tables:
        bind = op.get_bind()
        orphaned = bind.execute(sa.text("SELECT COUNT(*) FROM sources WHERE file_id IS NULL")).scalar_one()
        if orphaned:
            raise RuntimeError(
                "cannot downgrade catalog schema v2: sources exist without file_id"
            )

    for name in V2_INDEX_NAMES:
        op.execute(f"DROP INDEX IF EXISTS {name}")

    if not worker_catalog:
        for table in (
            "sync_item",
            "sync_run",
            "release_tracks",
            "recording_artists",
            "sources",
            "quality_upgrades",
            "files",
            "review_queue",
            "import_history",
            "manual_overrides",
            "recordings",
            "works",
            "releases",
        ):
            op.execute(f"DROP TABLE IF EXISTS {table}")
        return

    if "sources" in tables:
        columns = _columns("sources")
        if {"quality_upgrade_id", "sync_item_id", "evidence_json"}.issubset(columns):
            op.execute("ALTER TABLE sources RENAME TO sources_v2")
            op.execute(
                """
                CREATE TABLE sources (
                    id INTEGER PRIMARY KEY,
                    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
                    url TEXT,
                    kind TEXT,
                    notes TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )
            op.execute(
                "INSERT INTO sources (id, file_id, url, kind, notes, created_at) "
                "SELECT id, file_id, url, kind, notes, created_at FROM sources_v2"
            )
            op.execute("DROP TABLE sources_v2")

    for table in ("sync_item", "sync_run"):
        op.execute(f"DROP TABLE IF EXISTS {table}")

    if "candidate_file_id" in _columns("quality_upgrades"):
        op.execute("ALTER TABLE quality_upgrades DROP COLUMN candidate_file_id")
    for table in ("quality_upgrades", "review_queue", "files"):
        if "revision" in _columns(table):
            op.execute(f"ALTER TABLE {table} DROP COLUMN revision")
