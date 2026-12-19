from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from backend.models import Artist, Base

ROOT = Path(__file__).resolve().parents[2]


def make_alembic_config(database_path: Path) -> Config:
    config = Config(str(ROOT / "alembic.ini"))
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
