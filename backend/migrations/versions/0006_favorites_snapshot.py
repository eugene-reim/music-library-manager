"""favorites snapshot run metadata and active indexes

Revision ID: 0006_favorites_snapshot
Revises: 0005_worker_runtime
Create Date: 2026-12-20 00:00:00 UTC

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0006_favorites_snapshot"
down_revision: Union[str, None] = "0005_worker_runtime"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE_SQL = """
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
        created_at TEXT NOT NULL,
        trigger_type TEXT NOT NULL DEFAULT 'manual',
        diff_json TEXT NOT NULL DEFAULT '{}'
    )
"""

INDEX_SQL = (
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_sync_run_active_favorites "
    "ON sync_run(connection_id) WHERE playlist_uuid IS NULL AND status = 'running'",
    "CREATE INDEX IF NOT EXISTS idx_sync_run_favorites "
    "ON sync_run(connection_id, status, started_at)",
)


def _columns(table: str) -> set[str]:
    inspector = sa.inspect(op.get_bind())
    return {column["name"] for column in inspector.get_columns(table)}


def upgrade() -> None:
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "sync_run" not in tables:
        op.execute(TABLE_SQL)
    columns = _columns("sync_run")
    if "trigger_type" not in columns:
        op.execute("ALTER TABLE sync_run ADD COLUMN trigger_type TEXT NOT NULL DEFAULT 'manual'")
    if "diff_json" not in columns:
        op.execute("ALTER TABLE sync_run ADD COLUMN diff_json TEXT NOT NULL DEFAULT '{}'")
    for statement in INDEX_SQL:
        op.execute(statement)


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_sync_run_favorites")
    op.execute("DROP INDEX IF EXISTS uq_sync_run_active_favorites")
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "sync_run" in tables:
        columns = _columns("sync_run")
        if "diff_json" in columns:
            op.execute("ALTER TABLE sync_run DROP COLUMN diff_json")
        if "trigger_type" in columns:
            op.execute("ALTER TABLE sync_run DROP COLUMN trigger_type")
