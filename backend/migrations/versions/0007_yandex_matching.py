"""yandex favorites matching state and review metadata

Revision ID: 0007_yandex_matching
Revises: 0006_favorites_snapshot
Create Date: 2026-12-20 00:00:00 UTC

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0007_yandex_matching"
down_revision: Union[str, None] = "0006_favorites_snapshot"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLES = {
    "yandex_track_matches": """
        CREATE TABLE IF NOT EXISTS yandex_track_matches (
            id INTEGER PRIMARY KEY,
            connection_id TEXT NOT NULL DEFAULT 'default',
            track_id TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'missing',
            recording_id INTEGER REFERENCES recordings(id) ON DELETE SET NULL,
            file_id INTEGER REFERENCES files(id) ON DELETE SET NULL,
            stable_recording_id INTEGER REFERENCES recordings(id) ON DELETE SET NULL,
            stable_file_id INTEGER REFERENCES files(id) ON DELETE SET NULL,
            match_confidence TEXT,
            match_reason_code TEXT,
            match_evidence_json TEXT NOT NULL DEFAULT '{}',
            metadata_hash TEXT,
            candidate_pool_hash TEXT,
            reference_fingerprint BLOB,
            fingerprint_algorithm INTEGER,
            last_run_id TEXT REFERENCES sync_run(id) ON DELETE SET NULL,
            revision INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(connection_id, track_id)
        )
    """,
    "yandex_match_invalidations": """
        CREATE TABLE IF NOT EXISTS yandex_match_invalidations (
            id INTEGER PRIMARY KEY,
            connection_id TEXT NOT NULL DEFAULT 'default',
            track_id TEXT NOT NULL,
            recording_id INTEGER NOT NULL REFERENCES recordings(id) ON DELETE CASCADE,
            file_id INTEGER REFERENCES files(id) ON DELETE SET NULL,
            note TEXT,
            created_at TEXT NOT NULL,
            UNIQUE(connection_id, track_id, recording_id)
        )
    """,
}

COLUMNS = {
    "sync_item": (
        ("match_confidence", "match_confidence TEXT"),
        ("match_reason_code", "match_reason_code TEXT"),
        ("match_evidence_json", "match_evidence_json TEXT NOT NULL DEFAULT '{}'"),
        ("matched_at", "matched_at TEXT"),
        ("match_invalidated_at", "match_invalidated_at TEXT"),
    ),
    "review_queue": (
        (
            "review_kind",
            "review_kind TEXT NOT NULL DEFAULT 'file' CHECK (review_kind IN ('file', 'yandex_match'))",
        ),
        ("sync_item_id", "sync_item_id INTEGER REFERENCES sync_item(id) ON DELETE SET NULL"),
        ("connection_id", "connection_id TEXT"),
        ("track_id", "track_id TEXT"),
    ),
    "yandex_track_matches": (
        ("stable_recording_id", "stable_recording_id INTEGER REFERENCES recordings(id) ON DELETE SET NULL"),
        ("stable_file_id", "stable_file_id INTEGER REFERENCES files(id) ON DELETE SET NULL"),
        ("candidate_pool_hash", "candidate_pool_hash TEXT"),
    ),
}

INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_yandex_track_matches_status "
    "ON yandex_track_matches(status, connection_id)",
    "CREATE INDEX IF NOT EXISTS idx_yandex_match_invalidations_track "
    "ON yandex_match_invalidations(connection_id, track_id)",
    "CREATE INDEX IF NOT EXISTS idx_sync_item_match ON sync_item(status, match_confidence)",
    "CREATE INDEX IF NOT EXISTS idx_review_queue_yandex_match "
    "ON review_queue(review_kind, status, connection_id, track_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_review_queue_active_yandex_match "
    "ON review_queue(connection_id, track_id) "
    "WHERE review_kind='yandex_match' AND status IN ('pending', 'queued')",
)


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _columns(table: str) -> set[str]:
    if table not in _tables():
        return set()
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    for table, sql in TABLES.items():
        if table not in _tables():
            op.execute(sql)
    for table, columns in COLUMNS.items():
        existing = _columns(table)
        for name, ddl in columns:
            if name not in existing:
                op.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")
    for statement in INDEXES:
        op.execute(statement)


def downgrade() -> None:
    for name in (
        "uq_review_queue_active_yandex_match",
        "idx_review_queue_yandex_match",
        "idx_sync_item_match",
        "idx_yandex_match_invalidations_track",
        "idx_yandex_track_matches_status",
    ):
        op.execute(f"DROP INDEX IF EXISTS {name}")
    for table in ("yandex_match_invalidations", "yandex_track_matches"):
        op.execute(f"DROP TABLE IF EXISTS {table}")
    for table in ("review_queue", "sync_item"):
        existing = _columns(table)
        for name, _ddl in reversed(COLUMNS[table]):
            if name in existing:
                op.execute(f"ALTER TABLE {table} DROP COLUMN {name}")
