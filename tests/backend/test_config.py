from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy.engine import make_url

from backend.config import Settings


@pytest.fixture(autouse=True)
def clean_mlm_environment(monkeypatch):
    for key in list(__import__("os").environ):
        if key.startswith("MLM_"):
            monkeypatch.delenv(key, raising=False)


def test_defaults():
    settings = Settings(_env_file=None)

    assert settings.app_name == "Music Library Manager"
    assert settings.environment == "development"
    assert settings.api_prefix == "/api/v1"
    assert settings.database_path == Path("/music/database/catalog.sqlite3")
    assert settings.frontend_dist_path == Path("frontend/build")
    assert settings.database_url == "sqlite:////music/database/catalog.sqlite3"
    assert settings.sqlite_wal is True
    assert settings.sqlite_busy_timeout_ms == 5000
    assert settings.debug is False


def test_environment_overrides(monkeypatch, tmp_path):
    database_path = tmp_path / "nested" / "catalog.sqlite3"
    monkeypatch.setenv("MLM_APP_NAME", "Test Library")
    monkeypatch.setenv("MLM_ENVIRONMENT", "test")
    monkeypatch.setenv("MLM_API_PREFIX", "/api/test")
    monkeypatch.setenv("MLM_DATABASE_PATH", str(database_path))
    monkeypatch.setenv("MLM_FRONTEND_DIST_PATH", str(tmp_path / "dist"))
    monkeypatch.setenv("MLM_SQLITE_WAL", "false")
    monkeypatch.setenv("MLM_SQLITE_BUSY_TIMEOUT_MS", "1234")
    monkeypatch.setenv("MLM_DEBUG", "true")

    settings = Settings(_env_file=None)

    assert settings.app_name == "Test Library"
    assert settings.environment == "test"
    assert settings.api_prefix == "/api/test"
    assert settings.database_path == database_path
    assert settings.frontend_dist_path == tmp_path / "dist"
    assert settings.database_url == f"sqlite:///{database_path.as_posix()}"
    assert settings.sqlite_wal is False
    assert settings.sqlite_busy_timeout_ms == 1234
    assert settings.debug is True


def test_invalid_numeric_environment_value_is_rejected(monkeypatch):
    monkeypatch.setenv("MLM_SQLITE_BUSY_TIMEOUT_MS", "not-a-number")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_relative_database_path_is_resolved_for_url(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    settings = Settings(_env_file=None, database_path=Path("data/catalog.sqlite3"))
    assert settings.database_url == f"sqlite:///{(tmp_path / 'data' / 'catalog.sqlite3').as_posix()}"


def test_database_url_encodes_url_significant_characters(tmp_path):
    database_path = tmp_path / "a?b%20#c.sqlite3"
    settings = Settings(_env_file=None, database_path=database_path)
    parsed = make_url(settings.database_url)
    assert parsed.database == str(database_path.resolve())


def test_invalid_api_prefix_is_rejected(monkeypatch):
    for value in ("api/v1", "/api/v1/", "v1"):
        with monkeypatch.context() as patch:
            patch.setenv("MLM_API_PREFIX", value)
            with pytest.raises(ValidationError):
                Settings(_env_file=None)


def test_empty_database_path_is_rejected(monkeypatch):
    monkeypatch.setenv("MLM_DATABASE_PATH", "   ")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)
