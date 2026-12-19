"""worker runtime heartbeat and active job indexes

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

ACTIVE_REVIEW_INDEX_NAME = "uq_jobs_active_review_apply"
ACTIVE_INGEST_INDEX_NAME = "uq_jobs_active_ingest_snapshot"

ACTIVE_REVIEW_INDEX_SQL = (
    f"CREATE UNIQUE INDEX IF NOT EXISTS {ACTIVE_REVIEW_INDEX_NAME} "
    "ON jobs(review_id) "
    "WHERE type='review.apply' AND status IN ('queued', 'running', 'failed_retryable')"
)
LEGACY_ACTIVE_REVIEW_INDEX_SQL = (
    f"CREATE UNIQUE INDEX IF NOT EXISTS {ACTIVE_REVIEW_INDEX_NAME} "
    "ON jobs(review_id) "
    "WHERE type='review.apply' AND status IN ('queued', 'running')"
)
ACTIVE_INGEST_INDEX_SQL = (
    f"CREATE UNIQUE INDEX IF NOT EXISTS {ACTIVE_INGEST_INDEX_NAME} "
    "ON jobs(entity_id) "
    "WHERE type='ingest.process' AND status IN ('queued', 'running', 'failed_retryable')"
)

MIGRATION_DUPLICATE_SUMMARY = "duplicate active ingest job cancelled during migration"
MIGRATION_DUPLICATE_REVIEW_SUMMARY = "duplicate active review job cancelled during migration"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _cancel_duplicate_active_jobs(*, job_type, key_column, summary) -> None:
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "jobs" not in tables:
        return
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            f"SELECT id, {key_column}, status FROM jobs "
            f"WHERE type=:job_type AND {key_column} IS NOT NULL "
            "AND status IN ('queued', 'running', 'failed_retryable') "
            f"ORDER BY {key_column}, created_at, id"
        ),
        {"job_type": job_type},
    ).fetchall()
    kept_keys = set()
    now = _now_iso()
    for job_id, key_value, from_status in rows:
        if key_value not in kept_keys:
            kept_keys.add(key_value)
            continue
        bind.execute(
            sa.text(
                "UPDATE jobs SET status='cancelled', error_code='migration_duplicate', "
                "error_summary=:error_summary, finished_at=COALESCE(finished_at, :now), "
                "updated_at=:now, lease_until=NULL WHERE id=:job_id"
            ),
            {
                "error_summary": summary,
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


def _cancel_duplicate_active_ingest_jobs() -> None:
    _cancel_duplicate_active_jobs(
        job_type="ingest.process",
        key_column="entity_id",
        summary=MIGRATION_DUPLICATE_SUMMARY,
    )


def _cancel_duplicate_active_review_jobs() -> None:
    _cancel_duplicate_active_jobs(
        job_type="review.apply",
        key_column="review_id",
        summary=MIGRATION_DUPLICATE_REVIEW_SUMMARY,
    )


def upgrade() -> None:
    op.execute(HEARTBEAT_TABLE_SQL)
    _cancel_duplicate_active_ingest_jobs()
    op.execute(ACTIVE_INGEST_INDEX_SQL)
    op.execute(f"DROP INDEX IF EXISTS {ACTIVE_REVIEW_INDEX_NAME}")
    _cancel_duplicate_active_review_jobs()
    op.execute(ACTIVE_REVIEW_INDEX_SQL)


def downgrade() -> None:
    op.execute(f"DROP INDEX IF EXISTS {ACTIVE_INGEST_INDEX_NAME}")
    op.execute(f"DROP INDEX IF EXISTS {ACTIVE_REVIEW_INDEX_NAME}")
    op.execute(LEGACY_ACTIVE_REVIEW_INDEX_SQL)
    op.execute("DROP TABLE IF EXISTS worker_heartbeats")
