from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from backend.config import Settings
from backend.main import create_app
from backend.models import Artist, Base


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


def test_health_endpoint_reports_database_ok(tmp_path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        response = client.get("/api/v1/health")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "database": "ok",
        "app_name": "Test Library",
        "environment": "test",
        "worker": OFFLINE_WORKER,
    }


def test_health_endpoint_returns_503_when_database_is_unavailable(tmp_path):
    settings = make_settings(tmp_path)
    app = create_app(settings)
    settings.database_path.mkdir()
    with TestClient(app) as client:
        response = client.get("/api/v1/health")
    assert response.status_code == 503
    assert response.json() == {
        "status": "error",
        "database": "error",
        "app_name": "Test Library",
        "environment": "test",
        "worker": OFFLINE_WORKER,
    }


def test_meta_endpoint_exposes_non_secret_runtime_info(tmp_path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        response = client.get("/api/v1/meta")
    assert response.status_code == 200
    assert response.json() == {
        "api_version": "v1",
        "api_prefix": "/api/v1",
        "app_name": "Test Library",
        "environment": "test",
    }


def test_artists_skeleton_returns_typed_paginated_list(tmp_path):
    app = create_app(make_settings(tmp_path))
    Base.metadata.create_all(app.state.engine)
    with Session(app.state.engine) as session:
        session.add_all([
            Artist(name="Beta", name_key="beta", musicbrainz_id="mb-beta"),
            Artist(name="Alpha", name_key="alpha"),
        ])
        session.commit()
    with TestClient(app) as client:
        response = client.get("/api/v1/artists", params={"limit": 1, "offset": 0})
        second_response = client.get("/api/v1/artists", params={"limit": 10, "offset": 1})
    assert response.status_code == 200
    payload = response.json()
    assert payload["total"] == 2
    assert payload["limit"] == 1
    assert payload["offset"] == 0
    assert len(payload["items"]) == 1
    first = payload["items"][0]
    assert set(first) == {"id", "name", "name_key", "musicbrainz_id", "created_at"}
    assert first["name"] == "Alpha"
    assert first["musicbrainz_id"] is None
    assert first["created_at"]
    assert second_response.status_code == 200
    assert [item["name"] for item in second_response.json()["items"]] == ["Beta"]


def test_artists_skeleton_validates_pagination(tmp_path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        too_small = client.get("/api/v1/artists", params={"limit": 0})
        too_large = client.get("/api/v1/artists", params={"limit": 201})
        negative_offset = client.get("/api/v1/artists", params={"offset": -1})
    assert too_small.status_code == 422
    assert too_large.status_code == 422
    assert negative_offset.status_code == 422


def test_openapi_contains_typed_api_skeleton(tmp_path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        response = client.get("/openapi.json")
    assert response.status_code == 200
    schema = response.json()
    assert schema["info"]["title"] == "Test Library"
    for path in ("/api/v1/health", "/api/v1/meta", "/api/v1/artists"):
        assert path in schema["paths"]
    components = schema["components"]["schemas"]
    for name in (
        "HealthResponse",
        "HealthErrorResponse",
        "WorkerHealthResponse",
        "MetaResponse",
        "ArtistListResponse",
        "ArtistResponse",
    ):
        assert name in components


def test_serves_built_frontend_and_spa_fallback_without_masking_api_404(tmp_path):
    dist = tmp_path / "frontend-build"
    (dist / "_app" / "immutable").mkdir(parents=True)
    (dist / "index.html").write_text(
        '<!doctype html><html><body><div id="root">Svelte app shell</div></body></html>',
        encoding="utf-8",
    )
    (dist / "_app" / "immutable" / "app.js").write_text("console.log('frontend');", encoding="utf-8")
    app = create_app(make_settings(tmp_path))

    with TestClient(app) as client:
        root = client.get("/")
        spa_route = client.get("/library")
        asset = client.get("/_app/immutable/app.js")
        missing_api = client.get("/api/v1/does-not-exist")

    assert root.status_code == 200
    assert "text/html" in root.headers["content-type"]
    assert "Svelte app shell" in root.text
    assert spa_route.status_code == 200
    assert "Svelte app shell" in spa_route.text
    assert asset.status_code == 200
    assert "console.log('frontend')" in asset.text
    assert missing_api.status_code == 404
    assert "Svelte app shell" not in missing_api.text


def test_api_still_works_without_built_frontend(tmp_path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        health = client.get("/api/v1/health")
        missing_frontend = client.get("/library")
    assert health.status_code == 200
    assert missing_frontend.status_code == 404
