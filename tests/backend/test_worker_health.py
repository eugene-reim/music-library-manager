import os
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from backend.config import Settings
from backend.main import create_app

HEARTBEAT_TABLE_SQL = """
CREATE TABLE worker_heartbeats (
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

OFFLINE_WORKER = {
    "status": "offline",
    "worker_id": None,
    "heartbeat_at": None,
    "current_job_id": None,
    "current_job_type": None,
    "last_success_job_id": None,
    "last_success_job_type": None,
    "last_success_at": None,
}


@pytest.fixture(autouse=True)
def clean_mlm_environment(monkeypatch):
    for key in list(os.environ):
        if key.startswith("MLM_"):
            monkeypatch.delenv(key, raising=False)


def make_settings(tmp_path, **overrides):
    values = {
        "_env_file": None,
        "app_name": "Test Library",
        "environment": "test",
        "api_prefix": "/api/v1",
        "database_path": tmp_path / "catalog.sqlite3",
        "frontend_dist_path": tmp_path / "frontend-build",
        "sqlite_wal": True,
        "sqlite_busy_timeout_ms": 1000,
    }
    values.update(overrides)
    return Settings(**values)


def utc_iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def create_database(tmp_path, *, heartbeat_table=True):
    database_path = tmp_path / "catalog.sqlite3"
    connection = sqlite3.connect(database_path)
    try:
        if heartbeat_table:
            connection.execute(HEARTBEAT_TABLE_SQL)
            connection.commit()
    finally:
        connection.close()
    return database_path


def insert_heartbeat(
    database_path,
    *,
    worker_id="worker-a",
    status="idle",
    heartbeat_at=None,
    current_job_id=None,
    current_job_type=None,
    last_success_job_id=None,
    last_success_job_type=None,
    last_success_at=None,
    last_error_code=None,
    last_error_summary=None,
):
    stamp = heartbeat_at or utc_iso(datetime.now(timezone.utc))
    connection = sqlite3.connect(database_path)
    try:
        connection.execute(
            "INSERT INTO worker_heartbeats(worker_id, started_at, heartbeat_at, status, "
            "current_job_id, current_job_type, last_success_job_id, last_success_job_type, "
            "last_success_at, last_error_code, last_error_summary, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                worker_id,
                stamp,
                stamp,
                status,
                current_job_id,
                current_job_type,
                last_success_job_id,
                last_success_job_type,
                last_success_at,
                last_error_code,
                last_error_summary,
                stamp,
            ),
        )
        connection.commit()
    finally:
        connection.close()


def test_worker_stale_seconds_defaults_env_override_and_validation(tmp_path, monkeypatch):
    assert make_settings(tmp_path).worker_stale_seconds == 300
    monkeypatch.setenv("MLM_WORKER_STALE_SECONDS", "60")
    assert make_settings(tmp_path).worker_stale_seconds == 60
    with pytest.raises(ValidationError):
        make_settings(tmp_path, worker_stale_seconds=0)


def test_fresh_idle_heartbeat_reports_ready_and_last_success(tmp_path):
    database_path = create_database(tmp_path)
    now = datetime.now(timezone.utc)
    heartbeat_at = utc_iso(now)
    success_at = utc_iso(now - timedelta(seconds=30))
    insert_heartbeat(
        database_path,
        status="idle",
        heartbeat_at=heartbeat_at,
        last_success_job_id="job_old",
        last_success_job_type="ingest.process",
        last_success_at=success_at,
    )
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        response = client.get("/api/v1/health")
    assert response.status_code == 200
    worker = response.json()["worker"]
    assert worker == {
        "status": "ready",
        "worker_id": "worker-a",
        "heartbeat_at": heartbeat_at,
        "current_job_id": None,
        "current_job_type": None,
        "last_success_job_id": "job_old",
        "last_success_job_type": "ingest.process",
        "last_success_at": success_at,
    }


def test_fresh_running_heartbeat_with_current_job_reports_busy(tmp_path):
    database_path = create_database(tmp_path)
    heartbeat_at = utc_iso(datetime.now(timezone.utc))
    insert_heartbeat(
        database_path,
        status="running",
        heartbeat_at=heartbeat_at,
        current_job_id="job_active",
        current_job_type="ingest.process",
    )
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        response = client.get("/api/v1/health")
    assert response.status_code == 200
    worker = response.json()["worker"]
    assert worker["status"] == "busy"
    assert worker["worker_id"] == "worker-a"
    assert worker["current_job_id"] == "job_active"
    assert worker["current_job_type"] == "ingest.process"


def test_old_heartbeat_beyond_stale_threshold_reports_stale(tmp_path, monkeypatch):
    monkeypatch.setenv("MLM_WORKER_STALE_SECONDS", "60")
    database_path = create_database(tmp_path)
    old = utc_iso(datetime.now(timezone.utc) - timedelta(seconds=120))
    insert_heartbeat(
        database_path,
        status="running",
        heartbeat_at=old,
        current_job_id="job_old",
        current_job_type="review.apply",
    )
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        response = client.get("/api/v1/health")
    assert response.status_code == 200
    worker = response.json()["worker"]
    assert worker["status"] == "stale"
    assert worker["worker_id"] == "worker-a"
    assert worker["heartbeat_at"] == old
    assert worker["current_job_id"] == "job_old"
    assert worker["current_job_type"] == "review.apply"


def test_fresh_stopped_heartbeat_reports_offline(tmp_path):
    database_path = create_database(tmp_path)
    heartbeat_at = utc_iso(datetime.now(timezone.utc))
    insert_heartbeat(
        database_path,
        status="stopped",
        heartbeat_at=heartbeat_at,
        last_success_job_id="job_done",
        last_success_job_type="review.apply",
        last_success_at=heartbeat_at,
    )
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        response = client.get("/api/v1/health")
    assert response.status_code == 200
    worker = response.json()["worker"]
    assert worker["status"] == "offline"
    assert worker["worker_id"] == "worker-a"
    assert worker["last_success_job_id"] == "job_done"
    assert worker["last_success_job_type"] == "review.apply"
    assert worker["last_success_at"] == heartbeat_at


def test_absent_row_and_missing_table_report_offline_with_null_fields(tmp_path):
    empty_database = tmp_path / "empty" / "catalog.sqlite3"
    empty_database.parent.mkdir()
    create_database(empty_database.parent)
    missing_table_database = tmp_path / "missing-table" / "catalog.sqlite3"
    missing_table_database.parent.mkdir()
    create_database(missing_table_database.parent, heartbeat_table=False)
    for database_path in (empty_database, missing_table_database):
        app = create_app(make_settings(tmp_path, database_path=database_path))
        with TestClient(app) as client:
            response = client.get("/api/v1/health")
        assert response.status_code == 200
        assert response.json()["worker"] == OFFLINE_WORKER


def test_health_returns_503_with_worker_offline_when_database_unavailable(tmp_path):
    settings = make_settings(tmp_path)
    app = create_app(settings)
    settings.database_path.mkdir()
    with TestClient(app) as client:
        response = client.get("/api/v1/health")
    assert response.status_code == 503
    payload = response.json()
    assert payload["status"] == "error"
    assert payload["database"] == "error"
    assert payload["worker"] == OFFLINE_WORKER


def test_health_response_contains_no_paths_payloads_tokens_or_raw_errors(tmp_path):
    database_path = create_database(tmp_path)
    heartbeat_at = utc_iso(datetime.now(timezone.utc))
    connection = sqlite3.connect(database_path)
    try:
        connection.execute(
            "CREATE TABLE jobs (id TEXT PRIMARY KEY, payload_json TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO jobs(id, payload_json) VALUES(?, ?)",
            ("job_path", '{"inbox_path": "/home/user/inbox/private.flac", "token": "secret-token"}'),
        )
        connection.commit()
    finally:
        connection.close()
    insert_heartbeat(
        database_path,
        status="idle",
        heartbeat_at=heartbeat_at,
        last_error_code="raw_error",
        last_error_summary="/home/user/inbox/private.flac Bearer secret-token",
    )
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        response = client.get("/api/v1/health")
    assert response.status_code == 200
    text = response.text
    assert "/home/user" not in text
    assert "private.flac" not in text
    assert "secret-token" not in text
    assert "payload_json" not in text
    assert "raw_error" not in text
    assert set(response.json()["worker"]) == set(OFFLINE_WORKER)
