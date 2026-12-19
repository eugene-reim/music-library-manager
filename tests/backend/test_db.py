from types import SimpleNamespace

from sqlalchemy import text
from starlette.requests import Request

from backend.config import Settings
from backend.db import create_engine_from_settings, create_session_factory, get_db


def make_settings(tmp_path, **overrides):
    values = {
        "database_path": tmp_path / "nested" / "catalog.sqlite3",
        "sqlite_wal": True,
        "sqlite_busy_timeout_ms": 1234,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def test_engine_creates_parent_directory_and_applies_sqlite_pragmas(tmp_path):
    settings = make_settings(tmp_path)
    engine = create_engine_from_settings(settings)
    try:
        assert settings.database_path.parent.is_dir()
        with engine.connect() as connection:
            journal_mode = connection.execute(text("PRAGMA journal_mode")).scalar_one()
            busy_timeout = connection.execute(text("PRAGMA busy_timeout")).scalar_one()
            foreign_keys = connection.execute(text("PRAGMA foreign_keys")).scalar_one()
        assert settings.database_path.exists()
        assert str(journal_mode).lower() == "wal"
        assert int(busy_timeout) == 1234
        assert int(foreign_keys) == 1

        engine.dispose()
        with engine.connect() as reconnected:
            assert int(reconnected.execute(text("PRAGMA foreign_keys")).scalar_one()) == 1
            assert int(reconnected.execute(text("PRAGMA busy_timeout")).scalar_one()) == 1234
            assert str(reconnected.execute(text("PRAGMA journal_mode")).scalar_one()).lower() == "wal"
    finally:
        engine.dispose()


def test_wal_mode_can_be_disabled(tmp_path):
    settings = make_settings(tmp_path, sqlite_wal=False)
    engine = create_engine_from_settings(settings)
    try:
        with engine.connect() as connection:
            journal_mode = connection.execute(text("PRAGMA journal_mode")).scalar_one()
            assert str(journal_mode).lower() != "wal"
            assert int(connection.execute(text("PRAGMA foreign_keys")).scalar_one()) == 1
    finally:
        engine.dispose()


def test_disabling_wal_converts_existing_wal_database(tmp_path):
    enabled_settings = make_settings(tmp_path, sqlite_wal=True)
    enabled_engine = create_engine_from_settings(enabled_settings)
    try:
        with enabled_engine.begin() as connection:
            connection.execute(text("CREATE TABLE sample (id INTEGER PRIMARY KEY)"))
            assert str(connection.execute(text("PRAGMA journal_mode")).scalar_one()).lower() == "wal"
    finally:
        enabled_engine.dispose()

    disabled_settings = make_settings(tmp_path, sqlite_wal=False)
    disabled_engine = create_engine_from_settings(disabled_settings)
    try:
        with disabled_engine.connect() as connection:
            journal_mode = connection.execute(text("PRAGMA journal_mode")).scalar_one()
            assert str(journal_mode).lower() == "delete"
    finally:
        disabled_engine.dispose()


def test_session_factory_and_foreign_keys_enforce_relations(tmp_path):
    settings = make_settings(tmp_path)
    engine = create_engine_from_settings(settings)
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE parent (id INTEGER PRIMARY KEY)"))
            connection.execute(
                text(
                    "CREATE TABLE child ("
                    "id INTEGER PRIMARY KEY, "
                    "parent_id INTEGER NOT NULL REFERENCES parent(id))"
                )
            )
            connection.execute(text("INSERT INTO parent (id) VALUES (1)"))
        session_factory = create_session_factory(engine)
        with session_factory() as session:
            session.execute(text("INSERT INTO child (id, parent_id) VALUES (1, 1)"))
            session.commit()
            count = session.execute(text("SELECT COUNT(*) FROM child")).scalar_one()
        assert count == 1
        with session_factory() as session:
            import pytest
            from sqlalchemy.exc import IntegrityError

            with pytest.raises(IntegrityError):
                session.execute(text("INSERT INTO child (id, parent_id) VALUES (2, 999)"))
                session.commit()
            session.rollback()
    finally:
        engine.dispose()


def test_get_db_yields_and_closes_session():
    class FakeSession:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    session = FakeSession()

    def session_factory():
        return session
    request = Request({
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": [],
        "app": SimpleNamespace(state=SimpleNamespace(session_factory=session_factory)),
    })
    dependency = get_db(request)
    yielded = next(dependency)
    assert yielded is session
    assert session.closed is False
    assert next(dependency, None) is None
    assert session.closed is True
