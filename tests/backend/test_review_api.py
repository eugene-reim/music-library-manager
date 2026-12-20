import json
import os
import sqlite3
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from backend.config import Settings
from backend.main import create_app

ROOT = Path(__file__).resolve().parents[2]
STAMP = "2026-01-01T00:00:00+00:00"


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch, tmp_path):
    for key in list(os.environ):
        if key.startswith("MLM_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)


def make_settings(tmp_path):
    return Settings(
        _env_file=None,
        app_name="Test Library",
        environment="test",
        api_prefix="/api/v1",
        database_path=tmp_path / "catalog.sqlite3",
        frontend_dist_path=tmp_path / "missing-frontend",
        sqlite_wal=True,
        sqlite_busy_timeout_ms=1000,
    )


def migrate(database_path):
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "backend" / "migrations"))
    config.set_main_option("prepend_sys_path", str(ROOT))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{database_path.as_posix()}")
    command.upgrade(config, "head")


def seed_review(database_path, review_id=1, *, status="pending", reason="metadata_review",
                title="Song", revision=1, details=None, quarantined_path="/tmp/does-not-move.flac",
                created_at=STAMP):
    conn = sqlite3.connect(database_path)
    try:
        conn.execute(
            "INSERT INTO review_queue(id, inbox_path, quarantined_path, sha256, title, artist, album, "
            "reason, details_json, status, created_at, revision) VALUES("
            ":id, :inbox, :quarantined, :sha, :title, :artist, :album, :reason, :details, :status, :created, :revision)",
            {
                "id": review_id,
                "inbox": "inbox/song.flac",
                "quarantined": quarantined_path,
                "sha": f"sha-{review_id}",
                "title": title,
                "artist": "Artist",
                "album": "Album",
                "reason": reason,
                "details": json.dumps(details or {}, ensure_ascii=False),
                "status": status,
                "created": created_at,
                "revision": revision,
            },
        )
        conn.commit()
    finally:
        conn.close()


def make_app(tmp_path):
    database_path = tmp_path / "catalog.sqlite3"
    migrate(database_path)
    return create_app(make_settings(tmp_path)), database_path


def command_headers(key="key-1", revision=1):
    return {"Idempotency-Key": key, "If-Match": f'"{revision}"'}


def test_list_and_inspect_reviews_with_filters_pagination_and_etag(tmp_path):
    app, database_path = make_app(tmp_path)
    seed_review(database_path, 1, reason="metadata_review", title="Alpha", details={"n": 1})
    seed_review(database_path, 2, reason="review_similar_version", title="Beta", status="resolved", revision=3)
    with TestClient(app) as client:
        listed = client.get("/api/v1/reviews", params={"status": "pending", "limit": 10, "offset": 0})
        filtered = client.get("/api/v1/reviews", params={"reason": "review_similar_version"})
        detail = client.get("/api/v1/reviews/1")
        missing = client.get("/api/v1/reviews/999")
    assert listed.status_code == 200
    payload = listed.json()
    assert (payload["total"], payload["limit"], payload["offset"]) == (1, 10, 0)
    row = payload["items"][0]
    assert row["id"] == 1 and row["title"] == "Alpha" and row["revision"] == 1
    assert row["details"] == {"n": 1}
    assert filtered.status_code == 200
    assert [item["id"] for item in filtered.json()["items"]] == [2]
    assert detail.status_code == 200
    assert detail.headers["etag"] == '"1"'
    assert detail.json()["details"] == {"n": 1}
    assert missing.status_code == 404
    assert missing.headers["content-type"].startswith("application/problem+json")
    assert missing.json()["code"] == "review_not_found"
    assert "review" in missing.json()["detail"].lower()


def test_approve_creates_job_audit_and_idempotency_without_touching_review(tmp_path):
    app, database_path = make_app(tmp_path)
    seed_review(database_path, 1)
    body = {"artist": "Artist", "title": "Song", "album": "Album", "track": 2, "version_type": "live"}
    with TestClient(app) as client:
        first = client.post("/api/v1/reviews/1/approve", json=body, headers=command_headers())
        replay = client.post("/api/v1/reviews/1/approve", json=body, headers=command_headers())
        conflict = client.post("/api/v1/reviews/1/approve", json={**body, "title": "Other"}, headers=command_headers())
    assert first.status_code == 202
    result = first.json()
    assert result["status"] == "queued" and result["job_id"].startswith("job_")
    assert replay.status_code == 202 and replay.json() == result
    assert conflict.status_code == 409
    assert conflict.headers["content-type"].startswith("application/problem+json")
    assert conflict.json()["code"] == "idempotency_conflict"
    conn = sqlite3.connect(database_path)
    conn.row_factory = sqlite3.Row
    try:
        jobs = conn.execute("SELECT * FROM jobs").fetchall()
        audits = conn.execute("SELECT * FROM audit_events").fetchall()
        idem = conn.execute("SELECT * FROM idempotency_keys").fetchall()
        review = conn.execute("SELECT status, revision FROM review_queue WHERE id=1").fetchone()
        events = conn.execute("SELECT * FROM job_events").fetchall()
    finally:
        conn.close()
    assert len(jobs) == 1
    job = jobs[0]
    assert job["id"] == result["job_id"] and job["type"] == "review.apply" and job["status"] == "queued"
    assert job["review_id"] == 1 and job["revision"] == 1 and job["idempotency_key"] == "key-1"
    payload = json.loads(job["payload_json"])
    assert payload["review_id"] == 1 and payload["action"] == "approve" and payload["expected_revision"] == 1
    assert payload["metadata"]["artist"] == "Artist" and payload["metadata"]["title"] == "Song"
    assert payload["metadata"]["track"] == 2 and payload["metadata"]["version_type"] == "live"
    assert len(audits) == 1
    audit = audits[0]
    assert audit["action"] == "review.approve" and audit["outcome"] == "accepted"
    assert audit["entity_type"] == "review" and audit["entity_id"] == "1" and audit["job_id"] == job["id"]
    assert len(idem) == 1 and idem[0]["key"] == "key-1" and idem[0]["response_status"] == 202
    assert (review["status"], review["revision"]) == ("pending", 1)
    assert len(events) == 1 and events[0]["to_status"] == "queued"


def test_command_errors_use_problem_json_and_explain_corrections(tmp_path):
    app, database_path = make_app(tmp_path)
    seed_review(database_path, 1, revision=2)
    body = {"artist": "Artist", "title": "Song"}
    with TestClient(app) as client:
        missing_key = client.post("/api/v1/reviews/1/approve", json=body, headers={"If-Match": '"2"'})
        missing_match = client.post("/api/v1/reviews/1/approve", json=body, headers={"Idempotency-Key": "k1"})
        stale = client.post("/api/v1/reviews/1/approve", json=body, headers=command_headers("k2", 1))
        invalid = client.post("/api/v1/reviews/1/approve", json={"artist": ""}, headers=command_headers("k3", 2))
        empty_reject = client.post("/api/v1/reviews/1/reject", json={"note": "   "}, headers=command_headers("k4", 2))
        missing_reject = client.post("/api/v1/reviews/1/reject", json={}, headers=command_headers("k5", 2))
    for response, status, code in (
        (missing_key, 400, "missing_idempotency_key"),
        (missing_match, 428, "if_match_required"),
        (stale, 412, "stale_revision"),
        (invalid, 422, "validation_error"),
        (empty_reject, 422, "validation_error"),
        (missing_reject, 422, "validation_error"),
    ):
        assert response.status_code == status, response.text
        assert response.headers["content-type"].startswith("application/problem+json")
        payload = response.json()
        assert payload["status"] == status and payload["code"] == code
        assert payload["title"] and payload["detail"] and payload["instance"]
    assert "2" in stale.json()["detail"] and "1" in stale.json()["detail"]
    assert stale.json().get("request_id")
    assert invalid.json().get("errors")
    conn = sqlite3.connect(database_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0] == 0
    finally:
        conn.close()


def test_reject_and_requeue_create_jobs_and_audit(tmp_path):
    app, database_path = make_app(tmp_path)
    seed_review(database_path, 1)
    seed_review(database_path, 2)
    with TestClient(app) as client:
        rejected = client.post("/api/v1/reviews/1/reject", json={"note": "wrong version"}, headers=command_headers("reject-1"))
        requeued = client.post("/api/v1/reviews/2/requeue", headers=command_headers("requeue-2"))
    assert rejected.status_code == 202 and requeued.status_code == 202
    conn = sqlite3.connect(database_path)
    conn.row_factory = sqlite3.Row
    try:
        jobs = {row["review_id"]: dict(row) for row in conn.execute("SELECT * FROM jobs").fetchall()}
        audits = conn.execute("SELECT action, entity_id, outcome FROM audit_events ORDER BY id").fetchall()
        review1 = conn.execute("SELECT status, revision FROM review_queue WHERE id=1").fetchone()
    finally:
        conn.close()
    reject_payload = json.loads(jobs[1]["payload_json"])
    assert reject_payload["action"] == "reject" and reject_payload["note"] == "wrong version"
    requeue_payload = json.loads(jobs[2]["payload_json"])
    assert requeue_payload["action"] == "requeue" and "metadata" not in requeue_payload
    assert [(row["action"], row["entity_id"]) for row in audits] == [("review.reject", "1"), ("review.requeue", "2")]
    assert (review1["status"], review1["revision"]) == ("pending", 1)


def test_review_state_conflict_and_active_job_conflict(tmp_path):
    app, database_path = make_app(tmp_path)
    seed_review(database_path, 1, status="resolved")
    seed_review(database_path, 2)
    body = {"artist": "Artist", "title": "Song"}
    with TestClient(app) as client:
        resolved = client.post("/api/v1/reviews/1/approve", json=body, headers=command_headers("k1"))
        first = client.post("/api/v1/reviews/2/approve", json=body, headers=command_headers("k2"))
        second = client.post("/api/v1/reviews/2/approve", json=body, headers=command_headers("k3"))
    assert resolved.status_code == 409
    assert resolved.json()["code"] == "review_state_conflict"
    assert "pending" in resolved.json()["detail"] and "resolved" in resolved.json()["detail"]
    assert first.status_code == 202
    assert second.status_code == 409
    assert second.json()["code"] == "review_job_active"
    assert "queue" in second.json()["detail"].lower() or "job" in second.json()["detail"].lower()


def test_retry_scheduled_review_job_blocks_second_command_and_index(tmp_path):
    app, database_path = make_app(tmp_path)
    seed_review(database_path, 1)
    conn = sqlite3.connect(database_path)
    try:
        conn.execute(
            "INSERT INTO jobs(id, type, status, payload_json, review_id, entity_type, entity_id, "
            "created_at, updated_at) VALUES('job-retry', 'review.apply', 'failed_retryable', '{}', 1, "
            "'review', '1', ?, ?)",
            (STAMP, STAMP),
        )
        conn.commit()
        definition = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name='uq_jobs_active_review_apply'"
        ).fetchone()[0].lower()
        assert "status in ('queued', 'running', 'failed_retryable')" in definition
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO jobs(id, type, status, payload_json, review_id, entity_type, entity_id, "
                "created_at, updated_at) VALUES('job-second', 'review.apply', 'queued', '{}', 1, "
                "'review', '1', ?, ?)",
                (STAMP, STAMP),
            )
        conn.rollback()
    finally:
        conn.close()
    body = {"artist": "Artist", "title": "Song"}
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/reviews/1/approve", json=body, headers=command_headers("k-retry")
        )
    assert response.status_code == 409
    assert response.headers["content-type"].startswith("application/problem+json")
    payload = response.json()
    assert payload["code"] == "review_job_active"
    assert "job-retry" in payload["detail"]
    assert "retry" in payload["detail"]


def test_date_filter_and_logical_paths_in_responses(tmp_path):
    app, database_path = make_app(tmp_path)
    seed_review(database_path, 1, created_at="2026-01-01T10:00:00+00:00")
    seed_review(database_path, 2, created_at="2026-02-02T10:00:00+00:00",
                quarantined_path="/home/operator/Music/quarantine/metadata_review/song.mp3")
    with TestClient(app) as client:
        january = client.get("/api/v1/reviews", params={"date": "2026-01-01"})
        february = client.get("/api/v1/reviews", params={"date": "2026-02-02"})
        bad_date = client.get("/api/v1/reviews", params={"date": "02-02-2026"})
        detail = client.get("/api/v1/reviews/2")
        listed = client.get("/api/v1/reviews")
    assert [item["id"] for item in january.json()["items"]] == [1]
    assert [item["id"] for item in february.json()["items"]] == [2]
    assert bad_date.status_code == 422
    assert bad_date.json()["code"] == "validation_error"
    assert detail.json()["quarantined_path"] == "quarantine/metadata_review/song.mp3"
    assert "/home/operator" not in detail.text
    assert "/home/operator" not in listed.text


def test_unhandled_database_and_server_errors_are_problem_json(tmp_path):
    from sqlalchemy.exc import OperationalError

    app, _ = make_app(tmp_path)

    @app.get("/api/v1/_test-db-error")
    def db_error():
        raise OperationalError("SELECT 1", {}, Exception("/home/secret/path"))

    @app.get("/api/v1/_test-server-error")
    def server_error():
        raise RuntimeError("boom /home/secret/path")

    with TestClient(app, raise_server_exceptions=False) as client:
        db_response = client.get("/api/v1/_test-db-error")
        server_response = client.get("/api/v1/_test-server-error")
    assert db_response.status_code == 503
    assert db_response.headers["content-type"].startswith("application/problem+json")
    assert db_response.json()["code"] == "database_unavailable"
    assert "/home/secret" not in db_response.text
    assert server_response.status_code == 500
    assert server_response.headers["content-type"].startswith("application/problem+json")
    assert server_response.json()["code"] == "internal_error"
    assert "/home/secret" not in server_response.text


def test_unique_active_review_job_index_blocks_duplicate_queued_jobs(tmp_path):
    app, database_path = make_app(tmp_path)
    seed_review(database_path, 1)
    conn = sqlite3.connect(database_path)
    try:
        index_names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        assert "uq_jobs_active_review_apply" in index_names
        insert_sql = (
            "INSERT INTO jobs(id, type, status, payload_json, review_id, entity_type, entity_id, "
            "created_at, updated_at) VALUES(:id, 'review.apply', 'queued', '{}', 1, 'review', '1', :ts, :ts)"
        )
        conn.execute(insert_sql, {"id": "job-1", "ts": STAMP})
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(insert_sql, {"id": "job-2", "ts": STAMP})
        conn.rollback()
    finally:
        conn.close()


def test_review_api_rejects_yandex_match_kind(tmp_path):
    app, database_path = make_app(tmp_path)
    seed_review(database_path, 1)
    conn = sqlite3.connect(database_path)
    try:
        conn.execute(
            "UPDATE review_queue SET review_kind='yandex_match', connection_id='default', track_id='101:201' WHERE id=1"
        )
        before = conn.execute(
            "SELECT status, revision, review_kind, connection_id, track_id FROM review_queue WHERE id=1"
        ).fetchone()
        conn.commit()
    finally:
        conn.close()

    with TestClient(app) as client:
        listed = client.get("/api/v1/reviews")
        detail = client.get("/api/v1/reviews/1")
        approve = client.post(
            "/api/v1/reviews/1/approve",
            json={"artist": "Artist", "title": "Song"},
            headers=command_headers("kind-approve"),
        )
        reject = client.post(
            "/api/v1/reviews/1/reject",
            json={"note": "wrong"},
            headers=command_headers("kind-reject"),
        )
        requeue = client.post(
            "/api/v1/reviews/1/requeue",
            json={},
            headers=command_headers("kind-requeue"),
        )

    assert listed.status_code == 200 and listed.json()["total"] == 1
    assert detail.status_code == 200
    for response in (approve, reject, requeue):
        assert response.status_code == 409
        assert response.headers["content-type"].startswith("application/problem+json")
        assert response.json()["code"] == "review_kind_not_supported"
        assert "file review" in response.json()["detail"].lower()
        assert "/tmp" not in response.text
    conn = sqlite3.connect(database_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM idempotency_keys").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0] == 0
        after = conn.execute(
            "SELECT status, revision, review_kind, connection_id, track_id FROM review_queue WHERE id=1"
        ).fetchone()
    finally:
        conn.close()
    assert after == before
