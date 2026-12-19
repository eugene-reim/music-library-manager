from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from backend.config import Settings
from backend.main import create_app
from backend.models import Base, Artist


def make_settings(tmp_path):
    return Settings(
        _env_file=None,
        app_name="Test Library",
        environment="test",
        api_prefix="/api/v1",
        database_path=tmp_path / "catalog.sqlite3",
        sqlite_wal=True,
        sqlite_busy_timeout_ms=1000,
    )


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
    for name in ("HealthResponse", "MetaResponse", "ArtistListResponse", "ArtistResponse"):
        assert name in components
