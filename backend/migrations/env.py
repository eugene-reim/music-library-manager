from logging.config import fileConfig

from alembic import context
from sqlalchemy import inspect as sa_inspect

from backend.config import Settings
from backend.db import create_engine_from_url
from backend.models import Base
from backend.schema_compat import check_artists_table_compatibility

config = context.config
if config.config_file_name is not None:
    try:
        fileConfig(config.config_file_name, disable_existing_loggers=False)
    except Exception:
        pass

target_metadata = Base.metadata


def _migration_connection_settings() -> tuple[str, bool, int]:
    settings = Settings()
    configured_url = (config.get_main_option("sqlalchemy.url") or "").strip()
    if configured_url:
        return configured_url, settings.sqlite_wal, settings.sqlite_busy_timeout_ms
    return (
        settings.database_url,
        settings.sqlite_wal,
        settings.sqlite_busy_timeout_ms,
    )


def run_migrations_offline() -> None:
    url, _sqlite_wal, _timeout_ms = _migration_connection_settings()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def _preflight_existing_schema(connection) -> None:
    inspector = sa_inspect(connection)
    if "alembic_version" in inspector.get_table_names():
        return
    compatible, reason = check_artists_table_compatibility(inspector)
    if not compatible:
        raise RuntimeError(
            f"existing artists table is incompatible with baseline migration: {reason}"
        )


def run_migrations_online() -> None:
    url, sqlite_wal, timeout_ms = _migration_connection_settings()
    connectable = create_engine_from_url(
        url,
        sqlite_wal=sqlite_wal,
        sqlite_busy_timeout_ms=timeout_ms,
    )
    try:
        with connectable.connect() as preflight_connection:
            _preflight_existing_schema(preflight_connection)
        with connectable.connect() as connection:
            context.configure(
                connection=connection,
                target_metadata=target_metadata,
                render_as_batch=True,
            )
            with context.begin_transaction():
                context.run_migrations()
    finally:
        connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
