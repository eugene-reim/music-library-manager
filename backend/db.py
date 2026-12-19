from collections.abc import Generator
from pathlib import Path

from fastapi import Request
from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from backend.config import Settings


def _ensure_sqlite_parent(database_url: str) -> None:
    url = make_url(database_url)
    if url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:":
        return
    Path(url.database).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)


def create_engine_from_url(
    database_url: str,
    *,
    sqlite_wal: bool = True,
    sqlite_busy_timeout_ms: int = 5000,
) -> Engine:
    _ensure_sqlite_parent(database_url)
    timeout_ms = max(0, int(sqlite_busy_timeout_ms))
    timeout_seconds = timeout_ms / 1000.0
    url = make_url(database_url)
    connect_args = {"check_same_thread": False, "timeout": timeout_seconds}
    if url.get_backend_name() != "sqlite":
        connect_args = {}
    engine = create_engine(
        database_url,
        connect_args=connect_args,
        pool_pre_ping=True,
    )

    @event.listens_for(engine, "connect")
    def configure_sqlite_connection(dbapi_connection, _connection_record) -> None:
        if url.get_backend_name() != "sqlite":
            return
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute(f"PRAGMA busy_timeout={timeout_ms}")
            cursor.execute("PRAGMA foreign_keys=ON")
            if sqlite_wal:
                cursor.execute("PRAGMA journal_mode=WAL")
            else:
                cursor.execute("PRAGMA journal_mode=DELETE")
        finally:
            cursor.close()

    return engine


def create_engine_from_settings(settings: Settings) -> Engine:
    return create_engine_from_url(
        settings.database_url,
        sqlite_wal=settings.sqlite_wal,
        sqlite_busy_timeout_ms=settings.sqlite_busy_timeout_ms,
    )


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(
        bind=engine,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
        class_=Session,
    )


def get_db(request: Request) -> Generator[Session, None, None]:
    session_factory = request.app.state.session_factory
    session = session_factory()
    try:
        yield session
    finally:
        session.close()
