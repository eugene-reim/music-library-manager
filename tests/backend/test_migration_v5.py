import json
import os
import sqlite3
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from catalog_core import SCHEMA as WORKER_SCHEMA
from catalog_core import SCHEMA_VERSION, CatalogDB
from sqlalchemy import create_engine, inspect

ROOT = Path(__file__).resolve().parents[2]
STAMP = "2026-01-01T00:00:00+00:00"

HEARTBEAT_COLUMNS = {
    "worker_id",
    "started_at",
    "heartbeat_at",
    "status",
    "current_job_id",
    "current_job_type",
    "last_success_job_id",
    "last_success_job_type",
    "last_success_at",
    "last_error_code",
    "last_error_summary",
    "updated_at",
}


@pytest.fixture(autouse=True)
def isolated_migration_environment(monkeypatch, tmp_path):
    for key in list(os.environ):
        if key.startswith("MLM_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)


def make_alembic_config(database_path: Path) -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "backend" / "migrations"))
    config.set_main_option("prepend_sys_path", str(ROOT))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{database_path.as_posix()}")
    return config


def table_names(database_path: Path) -> set[str]:
    engine = create_engine(f"sqlite:///{database_path.as_posix()}")
    try:
        return set(inspect(engine).get_table_names())
    finally:
        engine.dispose()


def column_names(database_path: Path, table: str) -> set[str]:
    engine = create_engine(f"sqlite:///{database_path.as_posix()}")
    try:
        return {column["name"] for column in inspect(engine).get_columns(table)}
    finally:
        engine.dispose()


def index_sql(database_path: Path) -> dict[str, str]:
    connection = sqlite3.connect(database_path)
    try:
        return {
            row[0]: row[1] or ""
            for row in connection.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
    finally:
        connection.close()


def test_fresh_upgrade_head_creates_worker_runtime_schema(tmp_path):
    database_path = tmp_path / "fresh.sqlite3"
    command.upgrade(make_alembic_config(database_path), "head")

    assert "worker_heartbeats" in table_names(database_path)
    assert column_names(database_path, "worker_heartbeats") == HEARTBEAT_COLUMNS
    indexes = index_sql(database_path)
    assert "uq_jobs_active_ingest_snapshot" in indexes
    index_definition = indexes["uq_jobs_active_ingest_snapshot"].lower()
    assert "unique" in index_definition
    assert "on jobs(entity_id)" in index_definition
    assert "type='ingest.process'" in index_definition
    assert "status in ('queued', 'running', 'failed_retryable')" in index_definition
    review_definition = indexes["uq_jobs_active_review_apply"].lower()
    assert "unique" in review_definition
    assert "on jobs(review_id)" in review_definition
    assert "type='review.apply'" in review_definition
    assert "status in ('queued', 'running', 'failed_retryable')" in review_definition

    connection = sqlite3.connect(database_path)
    try:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0006_favorites_snapshot"
    finally:
        connection.close()


def test_upgrade_from_0004_cancels_duplicate_active_ingest_jobs(tmp_path):
    database_path = tmp_path / "duplicates.sqlite3"
    config = make_alembic_config(database_path)
    command.upgrade(config, "0004_review_workflow")
    connection = sqlite3.connect(database_path)
    try:
        connection.executescript(
            f"""
            INSERT INTO jobs(id, type, status, entity_type, entity_id, created_at, updated_at)
            VALUES
                ('job-old', 'ingest.process', 'queued', 'inbox_file', 'inbox/song.flac|10|1', '{STAMP}', '{STAMP}'),
                ('job-new', 'ingest.process', 'running', 'inbox_file', 'inbox/song.flac|10|1',
                    '2026-01-01T01:00:00+00:00', '2026-01-01T01:00:00+00:00'),
                ('job-other', 'ingest.process', 'failed_retryable', 'inbox_file', 'inbox/other.flac|20|2',
                    '{STAMP}', '{STAMP}');
            """
        )
        connection.commit()
    finally:
        connection.close()

    command.upgrade(config, "head")

    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        jobs = {
            row["id"]: dict(row)
            for row in connection.execute("SELECT * FROM jobs").fetchall()
        }
        assert set(jobs) == {"job-old", "job-new", "job-other"}
        assert jobs["job-old"]["status"] == "queued"
        assert jobs["job-old"]["error_code"] is None
        assert jobs["job-new"]["status"] == "cancelled"
        assert jobs["job-new"]["error_code"] == "migration_duplicate"
        summary = jobs["job-new"]["error_summary"]
        assert summary
        assert "inbox/song.flac" not in summary
        assert jobs["job-other"]["status"] == "failed_retryable"

        events = [
            dict(row)
            for row in connection.execute(
                "SELECT * FROM job_events WHERE job_id='job-new' ORDER BY id"
            ).fetchall()
        ]
        assert len(events) == 1
        assert events[0]["event"] == "cancelled"
        assert events[0]["from_status"] == "running"
        assert events[0]["to_status"] == "cancelled"
        assert json.loads(events[0]["details_json"])["error_code"] == "migration_duplicate"

        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO jobs(id, type, status, entity_type, entity_id, created_at, updated_at) "
                "VALUES('job-duplicate', 'ingest.process', 'queued', 'inbox_file', "
                "'inbox/song.flac|10|1', ?, ?)",
                (STAMP, STAMP),
            )
        connection.rollback()
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0006_favorites_snapshot"
    finally:
        connection.close()


def test_upgrade_from_0004_cancels_duplicate_active_review_jobs_and_rebuilds_index(tmp_path):
    database_path = tmp_path / "review-duplicates.sqlite3"
    config = make_alembic_config(database_path)
    command.upgrade(config, "0004_review_workflow")
    connection = sqlite3.connect(database_path)
    try:
        connection.executescript(
            f"""
            INSERT INTO review_queue(id, reason, details_json, status, created_at)
            VALUES(1, 'metadata_review', '{{}}', 'pending', '{STAMP}');
            INSERT INTO jobs(id, type, status, review_id, entity_type, entity_id, created_at, updated_at)
            VALUES
                ('job-review-old', 'review.apply', 'failed_retryable', 1, 'review', '1', '{STAMP}', '{STAMP}'),
                ('job-review-new', 'review.apply', 'queued', 1, 'review', '1',
                    '2026-01-01T01:00:00+00:00', '2026-01-01T01:00:00+00:00');
            """
        )
        connection.commit()
    finally:
        connection.close()

    command.upgrade(config, "head")

    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        jobs = {
            row["id"]: dict(row)
            for row in connection.execute("SELECT * FROM jobs").fetchall()
        }
        assert jobs["job-review-old"]["status"] == "failed_retryable"
        assert jobs["job-review-old"]["error_code"] is None
        assert jobs["job-review-new"]["status"] == "cancelled"
        assert jobs["job-review-new"]["error_code"] == "migration_duplicate"
        summary = jobs["job-review-new"]["error_summary"]
        assert summary
        assert STAMP not in summary
        events = [
            dict(row)
            for row in connection.execute(
                "SELECT * FROM job_events WHERE job_id='job-review-new' ORDER BY id"
            ).fetchall()
        ]
        assert len(events) == 1
        assert events[0]["event"] == "cancelled"
        assert events[0]["from_status"] == "queued"
        assert events[0]["to_status"] == "cancelled"
        assert json.loads(events[0]["details_json"])["error_code"] == "migration_duplicate"
        definition = index_sql(database_path)["uq_jobs_active_review_apply"].lower()
        assert "status in ('queued', 'running', 'failed_retryable')" in definition
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO jobs(id, type, status, review_id, entity_type, entity_id, created_at, updated_at) "
                "VALUES('job-review-dup', 'review.apply', 'failed_retryable', 1, 'review', '1', ?, ?)",
                (STAMP, STAMP),
            )
        connection.rollback()
    finally:
        connection.close()


def test_downgrade_to_0004_drops_only_worker_runtime_schema(tmp_path):
    database_path = tmp_path / "downgrade.sqlite3"
    config = make_alembic_config(database_path)
    command.upgrade(config, "head")
    connection = sqlite3.connect(database_path)
    try:
        connection.executescript(
            f"""
            INSERT INTO artists(id, name, name_key, created_at)
            VALUES(1, 'Artist', 'artist', '{STAMP}');
            INSERT INTO jobs(id, type, status, entity_type, entity_id, created_at, updated_at)
            VALUES('job-keep', 'ingest.process', 'succeeded', 'inbox_file', 'inbox/a.flac|1|1', '{STAMP}', '{STAMP}');
            INSERT INTO worker_heartbeats(worker_id, started_at, heartbeat_at, status, updated_at)
            VALUES('worker-1', '{STAMP}', '{STAMP}', 'idle', '{STAMP}');
            """
        )
        connection.commit()
    finally:
        connection.close()

    command.downgrade(config, "0004_review_workflow")

    tables = table_names(database_path)
    assert "worker_heartbeats" not in tables
    assert {"jobs", "job_events", "artists", "files", "review_queue"}.issubset(tables)
    indexes = index_sql(database_path)
    assert "uq_jobs_active_ingest_snapshot" not in indexes
    assert "uq_jobs_active_review_apply" in indexes
    review_definition = indexes["uq_jobs_active_review_apply"].lower()
    assert "status in ('queued', 'running')" in review_definition
    assert "failed_retryable" not in review_definition
    connection = sqlite3.connect(database_path)
    try:
        assert connection.execute("SELECT status FROM jobs WHERE id='job-keep'").fetchone()[0] == "succeeded"
        assert connection.execute("SELECT name FROM artists WHERE id=1").fetchone()[0] == "Artist"
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0004_review_workflow"
    finally:
        connection.close()


def test_worker_catalog_creates_heartbeat_table_index_and_reports_schema_version_6(tmp_path):
    database_path = tmp_path / "worker.sqlite3"
    db = CatalogDB(database_path)
    try:
        assert SCHEMA_VERSION == 7
        assert db._schema_version() == 7
        assert db.migrate() == 7
        assert column_names(database_path, "worker_heartbeats") == HEARTBEAT_COLUMNS
        indexes = index_sql(database_path)
        assert "uq_jobs_active_ingest_snapshot" in indexes
        assert "status in ('queued', 'running', 'failed_retryable')" in indexes[
            "uq_jobs_active_ingest_snapshot"
        ].lower()
        assert "status in ('queued', 'running', 'failed_retryable')" in indexes[
            "uq_jobs_active_review_apply"
        ].lower()
        version = db.conn.execute(
            "SELECT value FROM schema_meta WHERE key='schema_version'"
        ).fetchone()[0]
        assert version == "7"
    finally:
        db.close()


def test_worker_catalog_upgrade_from_v5_cancels_duplicate_active_jobs(tmp_path):
    database_path = tmp_path / "worker-v5-duplicates.sqlite3"
    connection = sqlite3.connect(database_path)
    try:
        connection.executescript(WORKER_SCHEMA)
        connection.execute("DROP INDEX IF EXISTS uq_jobs_active_ingest_snapshot")
        connection.execute("DROP INDEX IF EXISTS uq_jobs_active_review_apply")
        connection.execute(
            "CREATE UNIQUE INDEX uq_jobs_active_review_apply ON jobs(review_id) "
            "WHERE type='review.apply' AND status IN ('queued', 'running')"
        )
        connection.execute("DROP TABLE IF EXISTS worker_heartbeats")
        connection.execute(
            "INSERT INTO schema_meta(key, value) VALUES('schema_version', '5')"
        )
        connection.executescript(
            f"""
            INSERT INTO review_queue(id, reason, details_json, status, created_at)
            VALUES
                (1, 'metadata_review', '{{}}', 'pending', '{STAMP}'),
                (2, 'metadata_review', '{{}}', 'pending', '{STAMP}');
            INSERT INTO jobs(id, type, status, entity_type, entity_id, created_at, updated_at)
            VALUES
                ('ingest-old', 'ingest.process', 'queued', 'inbox_file', 'inbox/song.flac|10|1', '{STAMP}', '{STAMP}'),
                ('ingest-new', 'ingest.process', 'running', 'inbox_file', 'inbox/song.flac|10|1',
                    '2026-01-01T01:00:00+00:00', '2026-01-01T01:00:00+00:00'),
                ('ingest-other', 'ingest.process', 'failed_retryable', 'inbox_file', 'inbox/other.flac|20|2',
                    '{STAMP}', '{STAMP}');
            INSERT INTO jobs(id, type, status, review_id, entity_type, entity_id, created_at, updated_at)
            VALUES
                ('review-old', 'review.apply', 'failed_retryable', 1, 'review', '1', '{STAMP}', '{STAMP}'),
                ('review-new', 'review.apply', 'queued', 1, 'review', '1',
                    '2026-01-01T01:00:00+00:00', '2026-01-01T01:00:00+00:00');
            """
        )
        connection.commit()
    finally:
        connection.close()

    db = CatalogDB(database_path)
    try:
        assert db._schema_version() == 7
        assert column_names(database_path, "worker_heartbeats") == HEARTBEAT_COLUMNS
        jobs = {
            row["id"]: dict(row)
            for row in db.conn.execute("SELECT * FROM jobs").fetchall()
        }
        assert jobs["ingest-old"]["status"] == "queued"
        assert jobs["ingest-old"]["error_code"] is None
        assert jobs["ingest-new"]["status"] == "cancelled"
        assert jobs["ingest-new"]["error_code"] == "migration_duplicate"
        assert jobs["ingest-new"]["error_summary"]
        assert "inbox/" not in jobs["ingest-new"]["error_summary"]
        assert jobs["ingest-other"]["status"] == "failed_retryable"
        assert jobs["review-old"]["status"] == "failed_retryable"
        assert jobs["review-old"]["error_code"] is None
        assert jobs["review-new"]["status"] == "cancelled"
        assert jobs["review-new"]["error_code"] == "migration_duplicate"
        assert jobs["review-new"]["error_summary"]
        for job_id, from_status in (("ingest-new", "running"), ("review-new", "queued")):
            events = [
                dict(row)
                for row in db.conn.execute(
                    "SELECT * FROM job_events WHERE job_id=? ORDER BY id", (job_id,)
                ).fetchall()
            ]
            assert len(events) == 1
            assert events[0]["event"] == "cancelled"
            assert events[0]["from_status"] == from_status
            assert events[0]["to_status"] == "cancelled"
            assert json.loads(events[0]["details_json"])["error_code"] == "migration_duplicate"
        indexes = index_sql(database_path)
        assert "status in ('queued', 'running', 'failed_retryable')" in indexes[
            "uq_jobs_active_ingest_snapshot"
        ].lower()
        assert "status in ('queued', 'running', 'failed_retryable')" in indexes[
            "uq_jobs_active_review_apply"
        ].lower()
        with pytest.raises(sqlite3.IntegrityError):
            db.conn.execute(
                "INSERT INTO jobs(id, type, status, entity_type, entity_id, created_at, updated_at) "
                "VALUES('ingest-duplicate', 'ingest.process', 'queued', 'inbox_file', "
                "'inbox/song.flac|10|1', ?, ?)",
                (STAMP, STAMP),
            )
        db.conn.rollback()
        with pytest.raises(sqlite3.IntegrityError):
            db.conn.execute(
                "INSERT INTO jobs(id, type, status, review_id, entity_type, entity_id, created_at, updated_at) "
                "VALUES('review-duplicate', 'review.apply', 'failed_retryable', 1, 'review', '1', ?, ?)",
                (STAMP, STAMP),
            )
        db.conn.rollback()
    finally:
        db.close()
