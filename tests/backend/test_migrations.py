import os
import sqlite3
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from catalog_core import SCHEMA as WORKER_SCHEMA
from sqlalchemy import create_engine, inspect, text

from backend.models import Artist, Base

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def isolated_migration_environment(monkeypatch, tmp_path):
    for key in list(os.environ):
        if key.startswith("MLM_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)


def make_alembic_config(database_path: Path | None) -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "backend" / "migrations"))
    config.set_main_option("prepend_sys_path", str(ROOT))
    if database_path is not None:
        config.set_main_option("sqlalchemy.url", f"sqlite:///{database_path.as_posix()}")
    return config


def test_models_declare_baseline_artist_table():
    assert "artists" in Base.metadata.tables
    table = Base.metadata.tables["artists"]
    assert set(table.columns.keys()) == {"id", "name", "name_key", "musicbrainz_id", "created_at"}
    assert not table.c.name.nullable
    assert not table.c.name_key.nullable
    assert not table.c.created_at.nullable
    unique_columns = {
        tuple(column.name for column in constraint.columns)
        for constraint in table.constraints
        if constraint.__class__.__name__ == "UniqueConstraint"
    }
    assert ("name_key",) in unique_columns


def test_alembic_upgrade_creates_artists_and_downgrade_removes_it(tmp_path):
    database_path = tmp_path / "nested" / "catalog.sqlite3"
    config = make_alembic_config(database_path)

    command.upgrade(config, "head")

    assert database_path.is_file()
    engine = create_engine(f"sqlite:///{database_path.as_posix()}")
    try:
        inspector = inspect(engine)
        assert "artists" in inspector.get_table_names()
        assert "alembic_version" in inspector.get_table_names()
        columns = {column["name"]: column for column in inspector.get_columns("artists")}
        assert set(columns) == {"id", "name", "name_key", "musicbrainz_id", "created_at"}
        assert columns["name"]["nullable"] is False
        assert columns["name_key"]["nullable"] is False
        assert columns["created_at"]["nullable"] is False
        unique_constraints = inspector.get_unique_constraints("artists")
        assert any(constraint["column_names"] == ["name_key"] for constraint in unique_constraints)
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO artists(name, name_key, musicbrainz_id, created_at) "
                    "VALUES(:name, :name_key, :mbid, :created_at)"
                ),
                {"name": "Artist", "name_key": "artist", "mbid": "mb-1", "created_at": "2026-01-01T00:00:00+00:00"},
            )
            count = connection.execute(text("SELECT COUNT(*) FROM artists")).scalar_one()
        assert count == 1
    finally:
        engine.dispose()

    command.downgrade(config, "base")

    engine = create_engine(f"sqlite:///{database_path.as_posix()}")
    try:
        assert "artists" not in inspect(engine).get_table_names()
    finally:
        engine.dispose()


def test_explicit_alembic_url_wins_over_environment_path(monkeypatch, tmp_path):
    config_database = tmp_path / "config.sqlite3"
    env_database = tmp_path / "env.sqlite3"
    monkeypatch.setenv("MLM_DATABASE_PATH", str(env_database))
    config = make_alembic_config(config_database)

    command.upgrade(config, "head")

    assert config_database.exists()
    assert not env_database.exists()


def test_dotenv_database_path_is_used_when_config_url_is_empty(tmp_path):
    dotenv_database = tmp_path / "dotenv.sqlite3"
    (tmp_path / ".env").write_text(f"MLM_DATABASE_PATH={dotenv_database}\n", encoding="utf-8")
    config = make_alembic_config(None)

    command.upgrade(config, "head")

    assert dotenv_database.exists()


def test_environment_database_path_is_used_when_config_url_is_empty(monkeypatch, tmp_path):
    env_database = tmp_path / "env.sqlite3"
    monkeypatch.setenv("MLM_DATABASE_PATH", str(env_database))
    config = make_alembic_config(None)

    command.upgrade(config, "head")

    assert env_database.exists()


def test_upgrade_adopts_compatible_existing_worker_catalog(tmp_path):
    database_path = tmp_path / "worker.sqlite3"
    connection = sqlite3.connect(database_path)
    try:
        connection.executescript(WORKER_SCHEMA)
        connection.execute(
            "INSERT INTO artists(name, name_key, musicbrainz_id, created_at) VALUES(?, ?, ?, ?)",
            ("Existing Artist", "existing artist", "mb-existing", "2026-01-01T00:00:00+00:00"),
        )
        connection.commit()
    finally:
        connection.close()

    config = make_alembic_config(database_path)
    command.upgrade(config, "head")

    engine = create_engine(f"sqlite:///{database_path.as_posix()}")
    try:
        inspector = inspect(engine)
        assert "artists" in inspector.get_table_names()
        assert "alembic_version" in inspector.get_table_names()
        with engine.connect() as db_connection:
            version = db_connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            artists = db_connection.execute(text("SELECT name FROM artists")).scalars().all()
        assert version == "0006_favorites_snapshot"
        assert artists == ["Existing Artist"]
    finally:
        engine.dispose()

    with pytest.raises(RuntimeError, match="existing worker catalog"):
        command.downgrade(config, "base")

    connection = sqlite3.connect(database_path)
    try:
        assert connection.execute("SELECT COUNT(*) FROM artists").fetchone()[0] == 1
    finally:
        connection.close()


def test_incompatible_existing_artists_table_is_rejected_before_version_table(tmp_path):
    database_path = tmp_path / "incompatible.sqlite3"
    connection = sqlite3.connect(database_path)
    try:
        connection.execute("CREATE TABLE artists (id INTEGER PRIMARY KEY, title TEXT)")
        connection.execute("INSERT INTO artists (id, title) VALUES (1, 'Keep Me')")
        connection.commit()
    finally:
        connection.close()

    config = make_alembic_config(database_path)
    with pytest.raises(RuntimeError, match="incompatible"):
        command.upgrade(config, "head")

    connection = sqlite3.connect(database_path)
    try:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "alembic_version" not in tables
        assert connection.execute("SELECT title FROM artists").fetchone()[0] == "Keep Me"
    finally:
        connection.close()


def test_artist_model_roundtrip(tmp_path):
    database_path = tmp_path / "model.sqlite3"
    engine = create_engine(f"sqlite:///{database_path.as_posix()}")
    Base.metadata.create_all(engine)
    try:
        from sqlalchemy.orm import Session

        with Session(engine) as session:
            artist = Artist(name="Artist", name_key="artist", musicbrainz_id="mb-1")
            session.add(artist)
            session.commit()
            loaded = session.get(Artist, artist.id)
            assert loaded is not None
            assert loaded.name == "Artist"
            assert loaded.musicbrainz_id == "mb-1"
            assert loaded.created_at
    finally:
        engine.dispose()
