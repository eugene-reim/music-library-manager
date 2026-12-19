from pathlib import Path

import pytest
from pydantic import ValidationError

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
    monkeypatch.setenv("MLM_SQLITE_WAL", "false")
    monkeypatch.setenv("MLM_SQLITE_BUSY_TIMEOUT_MS", "1234")
    monkeypatch.setenv("MLM_DEBUG", "true")

    settings = Settings(_env_file=None)

    assert settings.app_name == "Test Library"
    assert settings.environment == "test"
    assert settings.api_prefix == "/api/test"
    assert settings.database_path == database_path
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
