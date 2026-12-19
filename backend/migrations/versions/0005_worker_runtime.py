"""worker runtime heartbeat and ingest snapshot index

Revision ID: 0005_worker_runtime
Revises: 0004_review_workflow
Create Date: 2026-12-19 00:00:00 UTC

"""
from datetime import datetime, timezone
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0005_worker_runtime"
down_revision: Union[str, None] = "0004_review_workflow"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

HEARTBEAT_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS worker_heartbeats (
    worker_id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    heartbeat_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('idle', 'running', 'stopped')),
    current_job_id TEXT,
    current_job_type TEXT,
    last_success_job_id TEXT,
    last_success_job_type TEXT,
    last_success_at TEXT,
    last_error_code TEXT,
    last_error_summary TEXT,
    updated_at TEXT NOT NULL
)
"""

ACTIVE_INGEST_INDEX_NAME = "uq_jobs_active_ingest_snapshot"

ACTIVE_INGEST_INDEX_SQL = (
    f"CREATE UNIQUE INDEX IF NOT EXISTS {ACTIVE_INGEST_INDEX_NAME} "
    "ON jobs(entity_id) "
    "WHERE type='ingest.process' AND status IN ('queued', 'running', 'failed_retryable')"
)

MIGRATION_DUPLICATE_SUMMARY = "duplicate active ingest job cancelled during migration"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _cancel_duplicate_active_ingest_jobs() -> None:
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "jobs" not in tables:
        return
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT id, entity_id, status FROM jobs "
            "WHERE type='ingest.process' AND entity_id IS NOT NULL "
            "AND status IN ('queued', 'running', 'failed_retryable') "
            "ORDER BY entity_id, created_at, id"
        )
    ).fetchall()
    kept_entity_ids = set()
    now = _now_iso()
    for job_id, entity_id, from_status in rows:
        if entity_id not in kept_entity_ids:
            kept_entity_ids.add(entity_id)
            continue
        bind.execute(
            sa.text(
                "UPDATE jobs SET status='cancelled', error_code='migration_duplicate', "
                "error_summary=:error_summary, finished_at=COALESCE(finished_at, :now), "
                "updated_at=:now, lease_until=NULL WHERE id=:job_id"
            ),
            {
                "error_summary": MIGRATION_DUPLICATE_SUMMARY,
                "now": now,
                "job_id": job_id,
            },
        )
        bind.execute(
            sa.text(
                "INSERT INTO job_events(job_id, event, from_status, to_status, details_json, created_at) "
                "VALUES(:job_id, 'cancelled', :from_status, 'cancelled', :details_json, :created_at)"
            ),
            {
                "job_id": job_id,
                "from_status": from_status,
                "details_json": '{"error_code": "migration_duplicate"}',
                "created_at": now,
            },
        )


def upgrade() -> None:
    op.execute(HEARTBEAT_TABLE_SQL)
    _cancel_duplicate_active_ingest_jobs()
    op.execute(ACTIVE_INGEST_INDEX_SQL)


def downgrade() -> None:
    op.execute(f"DROP INDEX IF EXISTS {ACTIVE_INGEST_INDEX_NAME}")
    op.execute("DROP TABLE IF EXISTS worker_heartbeats")
