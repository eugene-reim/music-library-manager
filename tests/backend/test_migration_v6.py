import os
import sqlite3
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from catalog_core import SCHEMA_VERSION, CatalogDB
from sqlalchemy import create_engine, inspect

ROOT = Path(__file__).resolve().parents[2]
STAMP = "2026-01-01T00:00:00+00:00"


@pytest.fixture(autouse=True)
def isolated_migration_environment(monkeypatch, tmp_path):
    for key in list(os.environ):
        if key.startswith("MLM_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)


def make_alembic_config(database_path: Path) -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "backend" / "migrations"))
    config.set_main_option("prepend_sys_path", str(ROOT))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{database_path.as_posix()}")
    return config


def columns(database_path: Path, table: str) -> set[str]:
    engine = create_engine(f"sqlite:///{database_path.as_posix()}")
    try:
        return {column["name"] for column in inspect(engine).get_columns(table)}
    finally:
        engine.dispose()


def index_sql(database_path: Path) -> dict[str, str]:
    connection = sqlite3.connect(database_path)
    try:
        return {
            row[0]: row[1] or ""
            for row in connection.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
    finally:
        connection.close()


def test_fresh_upgrade_head_creates_favorites_snapshot_schema(tmp_path):
    database_path = tmp_path / "fresh.sqlite3"
    command.upgrade(make_alembic_config(database_path), "head")

    assert {"trigger_type", "diff_json"}.issubset(columns(database_path, "sync_run"))
    indexes = index_sql(database_path)
    assert "uq_sync_run_active_favorites" in indexes
    active_definition = indexes["uq_sync_run_active_favorites"].lower()
    assert "unique" in active_definition
    assert "on sync_run(connection_id)" in active_definition
    assert "playlist_uuid is null" in active_definition
    assert "status = 'running'" in active_definition
    assert "idx_sync_run_favorites" in indexes
    connection = sqlite3.connect(database_path)
    try:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0006_favorites_snapshot"
    finally:
        connection.close()


def test_upgrade_from_0005_preserves_sync_rows_and_enforces_active_favorites(tmp_path):
    database_path = tmp_path / "upgrade.sqlite3"
    config = make_alembic_config(database_path)
    command.upgrade(config, "0005_worker_runtime")
    connection = sqlite3.connect(database_path)
    try:
        connection.execute(
            "INSERT INTO sync_run(id, connection_id, playlist_uuid, status, started_at, finished_at, "
            "added_count, removed_count, snapshot_hash, created_at) "
            "VALUES('sync-old', 'default', NULL, 'succeeded', ?, ?, 2, 1, 'hash-old', ?)",
            (STAMP, STAMP, STAMP),
        )
        connection.execute(
            "INSERT INTO sync_item(run_id, connection_id, playlist_uuid, track_id, status, title, "
            "artists_json, created_at) VALUES('sync-old', 'default', NULL, '101:201', 'missing', "
            "'Song', '[\"Artist\"]', ?)",
            (STAMP,),
        )
        connection.commit()
    finally:
        connection.close()

    command.upgrade(config, "head")

    assert {"trigger_type", "diff_json"}.issubset(columns(database_path, "sync_run"))
    connection = sqlite3.connect(database_path)
    try:
        row = connection.execute(
            "SELECT connection_id, status, trigger_type, diff_json, snapshot_hash FROM sync_run WHERE id='sync-old'"
        ).fetchone()
        assert row == ("default", "succeeded", "manual", "{}", "hash-old")
        item = connection.execute(
            "SELECT track_id, status, title FROM sync_item WHERE run_id='sync-old'"
        ).fetchone()
        assert item == ("101:201", "missing", "Song")
        connection.execute(
            "INSERT INTO sync_run(id, connection_id, status, started_at, created_at) "
            "VALUES('sync-running', 'default', 'running', ?, ?)",
            (STAMP, STAMP),
        )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO sync_run(id, connection_id, status, started_at, created_at) "
                "VALUES('sync-running-2', 'default', 'running', ?, ?)",
                (STAMP, STAMP),
            )
        connection.rollback()
        connection.execute(
            "INSERT INTO sync_run(id, connection_id, playlist_uuid, status, started_at, created_at) "
            "VALUES('playlist-running', 'default', 'lk.playlist', 'running', ?, ?)",
            (STAMP, STAMP),
        )
        connection.execute(
            "INSERT INTO sync_run(id, connection_id, status, started_at, created_at) "
            "VALUES('other-connection', 'other', 'running', ?, ?)",
            (STAMP, STAMP),
        )
        connection.commit()
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0006_favorites_snapshot"
    finally:
        connection.close()


def test_downgrade_to_0005_drops_only_favorites_snapshot_additions(tmp_path):
    database_path = tmp_path / "downgrade.sqlite3"
    config = make_alembic_config(database_path)
    command.upgrade(config, "head")
    connection = sqlite3.connect(database_path)
    try:
        connection.execute(
            "INSERT INTO sync_run(id, connection_id, status, started_at, created_at, trigger_type, diff_json) "
            "VALUES('sync-keep', 'default', 'succeeded', ?, ?, 'manual', '{}')",
            (STAMP, STAMP),
        )
        connection.commit()
    finally:
        connection.close()

    command.downgrade(config, "0005_worker_runtime")

    assert {"trigger_type", "diff_json"}.isdisjoint(columns(database_path, "sync_run"))
    indexes = index_sql(database_path)
    assert "uq_sync_run_active_favorites" not in indexes
    assert "idx_sync_run_favorites" not in indexes
    connection = sqlite3.connect(database_path)
    try:
        assert connection.execute("SELECT id, status FROM sync_run WHERE id='sync-keep'").fetchone() == (
            "sync-keep",
            "succeeded",
        )
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0005_worker_runtime"
    finally:
        connection.close()


def test_worker_catalog_upgrade_from_v6_adds_sync_columns_and_preserves_rows(tmp_path):
    database_path = tmp_path / "worker-v6.sqlite3"
    db = CatalogDB(database_path)
    try:
        assert SCHEMA_VERSION == 7
        assert db._schema_version() == 7
        assert {"sync_run", "sync_item"}.issubset(
            {row[0] for row in db.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        )
        assert {"trigger_type", "diff_json"}.issubset(columns(database_path, "sync_run"))
        assert "uq_sync_run_active_favorites" in index_sql(database_path)
        assert "idx_sync_run_favorites" in index_sql(database_path)
    finally:
        db.close()

    connection = sqlite3.connect(database_path)
    try:
        connection.execute("DROP INDEX IF EXISTS uq_sync_run_active_favorites")
        connection.execute("DROP INDEX IF EXISTS idx_sync_run_favorites")
        connection.execute("ALTER TABLE sync_run DROP COLUMN trigger_type")
        connection.execute("ALTER TABLE sync_run DROP COLUMN diff_json")
        connection.execute(
            "INSERT INTO sync_run(id, connection_id, status, started_at, created_at) "
            "VALUES('sync-v6', 'default', 'succeeded', ?, ?)",
            (STAMP, STAMP),
        )
        connection.execute("UPDATE schema_meta SET value='6' WHERE key='schema_version'")
        connection.commit()
    finally:
        connection.close()

    migrated = CatalogDB(database_path)
    try:
        assert migrated._schema_version() == 7
        assert {"trigger_type", "diff_json"}.issubset(columns(database_path, "sync_run"))
        assert "uq_sync_run_active_favorites" in index_sql(database_path)
        assert "idx_sync_run_favorites" in index_sql(database_path)
        row = migrated.conn.execute(
            "SELECT trigger_type, diff_json FROM sync_run WHERE id='sync-v6'"
        ).fetchone()
        assert tuple(row) == ("manual", "{}")
    finally:
        migrated.close()


def test_worker_catalog_creates_missing_sync_tables_for_old_v6_database(tmp_path):
    database_path = tmp_path / "worker-v6-no-sync.sqlite3"
    db = CatalogDB(database_path)
    try:
        db.conn.execute("DROP TABLE sync_item")
        db.conn.execute("DROP TABLE sync_run")
        db.conn.execute("UPDATE schema_meta SET value='6' WHERE key='schema_version'")
        db.conn.commit()
    finally:
        db.close()

    db = CatalogDB(database_path)
    try:
        assert db._schema_version() == 7
        assert {"sync_run", "sync_item"}.issubset(
            {row[0] for row in db.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        )
        assert {"trigger_type", "diff_json"}.issubset(columns(database_path, "sync_run"))
    finally:
        db.close()
