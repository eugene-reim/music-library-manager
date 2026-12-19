"""review workflow operational tables

Revision ID: 0004_review_workflow
Revises: 0003_duplicate_checks
Create Date: 2026-12-19 00:00:00 UTC

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0004_review_workflow"
down_revision: Union[str, None] = "0003_duplicate_checks"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE_SQL = (
    """
    CREATE TABLE IF NOT EXISTS jobs (
        id TEXT PRIMARY KEY,
        type TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'queued' CHECK (
            status IN ('queued', 'running', 'succeeded', 'failed_retryable', 'failed_terminal', 'cancelled')
        ),
        payload_json TEXT NOT NULL DEFAULT '{}',
        result_json TEXT,
        review_id INTEGER REFERENCES review_queue(id),
        sync_item_id INTEGER,
        quality_upgrade_id INTEGER,
        entity_type TEXT,
        entity_id TEXT,
        revision INTEGER,
        idempotency_key TEXT,
        attempt_count INTEGER NOT NULL DEFAULT 0,
        max_attempts INTEGER NOT NULL DEFAULT 3,
        worker_id TEXT,
        lease_until TEXT,
        next_run_at TEXT,
        error_code TEXT,
        error_summary TEXT,
        retry_of_job_id TEXT REFERENCES jobs(id),
        created_at TEXT NOT NULL,
        started_at TEXT,
        finished_at TEXT,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS job_attempts (
        id INTEGER PRIMARY KEY,
        job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
        attempt_number INTEGER NOT NULL,
        worker_id TEXT,
        status TEXT NOT NULL,
        error_code TEXT,
        error_summary TEXT,
        started_at TEXT NOT NULL,
        finished_at TEXT,
        lease_until TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS job_events (
        id INTEGER PRIMARY KEY,
        job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
        event TEXT NOT NULL,
        from_status TEXT,
        to_status TEXT,
        details_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS idempotency_keys (
        key TEXT NOT NULL,
        method TEXT NOT NULL,
        path TEXT NOT NULL,
        actor_id TEXT NOT NULL DEFAULT 'local_operator',
        body_hash TEXT NOT NULL,
        response_status INTEGER NOT NULL,
        response_json TEXT NOT NULL,
        job_id TEXT,
        created_at TEXT NOT NULL,
        PRIMARY KEY (key, method, path, actor_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS audit_events (
        id INTEGER PRIMARY KEY,
        occurred_at TEXT NOT NULL,
        actor_type TEXT NOT NULL,
        actor_id TEXT NOT NULL,
        action TEXT NOT NULL,
        entity_type TEXT,
        entity_id TEXT,
        request_id TEXT,
        job_id TEXT,
        outcome TEXT NOT NULL,
        safe_details_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
)

INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status)",
    "CREATE INDEX IF NOT EXISTS idx_jobs_type_status ON jobs(type, status)",
    "CREATE INDEX IF NOT EXISTS idx_jobs_review ON jobs(review_id)",
    "CREATE INDEX IF NOT EXISTS idx_jobs_lease ON jobs(lease_until)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_jobs_active_review_apply ON jobs(review_id) "
    "WHERE type='review.apply' AND status IN ('queued', 'running')",
    "CREATE INDEX IF NOT EXISTS idx_job_attempts_job ON job_attempts(job_id)",
    "CREATE INDEX IF NOT EXISTS idx_job_events_job ON job_events(job_id)",
    "CREATE INDEX IF NOT EXISTS idx_idempotency_job ON idempotency_keys(job_id)",
    "CREATE INDEX IF NOT EXISTS idx_audit_entity ON audit_events(entity_type, entity_id)",
    "CREATE INDEX IF NOT EXISTS idx_audit_occurred ON audit_events(occurred_at)",
    "CREATE INDEX IF NOT EXISTS idx_audit_job ON audit_events(job_id)",
)


def upgrade() -> None:
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    for statement in TABLE_SQL:
        table_name = statement.split("EXISTS", 1)[1].strip().split()[0]
        if table_name not in tables:
            op.execute(statement)
    for statement in INDEX_SQL:
        op.execute(statement)


def downgrade() -> None:
    for table in ("audit_events", "idempotency_keys", "job_events", "job_attempts", "jobs"):
        op.execute(f"DROP TABLE IF EXISTS {table}")
