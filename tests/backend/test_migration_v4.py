import os
import sqlite3
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from catalog_core import SCHEMA as WORKER_SCHEMA
from sqlalchemy import create_engine, inspect

ROOT = Path(__file__).resolve().parents[2]
STAMP = "2026-01-01T00:00:00+00:00"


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


def tables(database_path: Path) -> set[str]:
    engine = create_engine(f"sqlite:///{database_path.as_posix()}")
    try:
        return set(inspect(engine).get_table_names())
    finally:
        engine.dispose()


def columns(database_path: Path, table: str) -> set[str]:
    engine = create_engine(f"sqlite:///{database_path.as_posix()}")
    try:
        return {column["name"] for column in inspect(engine).get_columns(table)}
    finally:
        engine.dispose()


def test_fresh_upgrade_head_creates_operational_tables(tmp_path):
    database_path = tmp_path / "fresh.sqlite3"
    command.upgrade(make_alembic_config(database_path), "head")

    names = tables(database_path)
    expected = {"jobs", "job_attempts", "job_events", "idempotency_keys", "audit_events"}
    assert expected.issubset(names)
    assert {
        "id", "type", "status", "payload_json", "result_json", "review_id",
        "attempt_count", "max_attempts", "worker_id", "lease_until", "error_code",
        "error_summary", "created_at", "updated_at",
    }.issubset(columns(database_path, "jobs"))
    assert {
        "id", "occurred_at", "actor_type", "actor_id", "action", "entity_type",
        "entity_id", "request_id", "job_id", "outcome", "safe_details_json",
    }.issubset(columns(database_path, "audit_events"))
    assert {"key", "method", "path", "actor_id", "body_hash", "response_status", "response_json"}.issubset(
        columns(database_path, "idempotency_keys")
    )
    connection = sqlite3.connect(database_path)
    try:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0006_favorites_snapshot"
        columns_jobs = columns(database_path, "jobs")
        assert "entity_type" in columns_jobs and "entity_id" in columns_jobs
        assert "idempotency_key" in columns_jobs and "retry_of_job_id" in columns_jobs
    finally:
        connection.close()


def test_worker_catalog_upgrade_keeps_data_and_adds_operational_tables(tmp_path):
    database_path = tmp_path / "worker.sqlite3"
    connection = sqlite3.connect(database_path)
    try:
        connection.executescript(WORKER_SCHEMA)
        connection.execute("INSERT INTO schema_meta(key, value) VALUES('schema_version', '5')")
        connection.executescript(
            f"""
            INSERT INTO artists(id, name, name_key, created_at) VALUES (1, 'Artist', 'artist', '{STAMP}');
            INSERT INTO review_queue(id, sha256, title, artist, reason, details_json, status, created_at, revision)
            VALUES (1, 'sha-review', 'Song', 'Artist', 'metadata_review', '{{}}', 'pending', '{STAMP}', 1);
            """
        )
        connection.commit()
    finally:
        connection.close()
    command.upgrade(make_alembic_config(database_path), "head")

    assert {"jobs", "job_attempts", "job_events", "idempotency_keys", "audit_events"}.issubset(tables(database_path))
    connection = sqlite3.connect(database_path)
    try:
        assert connection.execute("SELECT COUNT(*) FROM review_queue WHERE id=1").fetchone()[0] == 1
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0006_favorites_snapshot"
    finally:
        connection.close()


def test_downgrade_to_0003_removes_only_operational_tables(tmp_path):
    database_path = tmp_path / "downgrade.sqlite3"
    config = make_alembic_config(database_path)
    command.upgrade(config, "head")

    command.downgrade(config, "0003_duplicate_checks")

    names = tables(database_path)
    assert {"jobs", "job_attempts", "job_events", "idempotency_keys", "audit_events"}.isdisjoint(names)
    assert {"files", "duplicate_checks", "review_queue"}.issubset(names)
    connection = sqlite3.connect(database_path)
    try:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0003_duplicate_checks"
    finally:
        connection.close()
