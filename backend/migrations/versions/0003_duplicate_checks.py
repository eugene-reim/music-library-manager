"""duplicate check results

Revision ID: 0003_duplicate_checks
Revises: 0002_catalog_v2
Create Date: 2026-12-19 00:00:00 UTC

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0003_duplicate_checks"
down_revision: Union[str, None] = "0002_catalog_v2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS duplicate_checks (
    id INTEGER PRIMARY KEY,
    checked_at TEXT NOT NULL,
    decision TEXT NOT NULL CHECK (
        decision IN (
            'duplicate_exact',
            'duplicate_acoustic',
            'review_similar_version',
            'review_possible_duplicate',
            'no_match'
        )
    ),
    reason TEXT,
    source TEXT NOT NULL DEFAULT 'import' CHECK (
        source IN ('import', 'recompute', 'upgrade', 'migration')
    ),
    incoming_sha256 TEXT,
    incoming_path TEXT,
    incoming_version_key TEXT,
    matched_file_id INTEGER REFERENCES files(id),
    matched_recording_id INTEGER REFERENCES recordings(id),
    similarity REAL,
    coverage REAL,
    offset_frames INTEGER,
    overlap_frames INTEGER,
    score REAL,
    same_version INTEGER NOT NULL DEFAULT 0,
    details_json TEXT NOT NULL DEFAULT '{}'
)
"""

INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_duplicate_checks_incoming_sha "
    "ON duplicate_checks(incoming_sha256)",
    "CREATE INDEX IF NOT EXISTS idx_duplicate_checks_matched_file "
    "ON duplicate_checks(matched_file_id)",
    "CREATE INDEX IF NOT EXISTS idx_duplicate_checks_decision "
    "ON duplicate_checks(decision)",
    "CREATE INDEX IF NOT EXISTS idx_duplicate_checks_source "
    "ON duplicate_checks(source)",
    "CREATE INDEX IF NOT EXISTS idx_duplicate_checks_checked_at "
    "ON duplicate_checks(checked_at)",
)


def upgrade() -> None:
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "duplicate_checks" not in tables:
        op.execute(CREATE_TABLE_SQL)
    for statement in INDEX_SQL:
        op.execute(statement)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS duplicate_checks")
