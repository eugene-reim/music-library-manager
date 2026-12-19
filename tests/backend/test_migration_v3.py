import os
import sqlite3
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from catalog_core import SCHEMA as WORKER_SCHEMA
from catalog_core import YANDEX_PLAYLIST_SCHEMA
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


def table_names(database_path: Path) -> set[str]:
    engine = create_engine(f"sqlite:///{database_path.as_posix()}")
    try:
        return set(inspect(engine).get_table_names())
    finally:
        engine.dispose()


def column_names(database_path: Path, table: str) -> set[str]:
    engine = create_engine(f"sqlite:///{database_path.as_posix()}")
    try:
        return {column["name"] for column in inspect(engine).get_columns(table)}
    finally:
        engine.dispose()


def test_upgrade_head_creates_duplicate_checks_table_on_fresh_database(tmp_path):
    database_path = tmp_path / "fresh.sqlite3"
    config = make_alembic_config(database_path)

    command.upgrade(config, "head")

    assert "duplicate_checks" in table_names(database_path)
    assert {
        "id",
        "checked_at",
        "decision",
        "reason",
        "source",
        "incoming_sha256",
        "incoming_path",
        "incoming_version_key",
        "matched_file_id",
        "matched_recording_id",
        "similarity",
        "coverage",
        "offset_frames",
        "overlap_frames",
        "score",
        "same_version",
        "details_json",
    }.issubset(column_names(database_path, "duplicate_checks"))
    connection = sqlite3.connect(database_path)
    try:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0006_favorites_snapshot"
    finally:
        connection.close()


def test_worker_catalog_upgrades_with_duplicate_checks_and_keeps_data(tmp_path):
    database_path = tmp_path / "worker.sqlite3"
    connection = sqlite3.connect(database_path)
    try:
        connection.executescript(WORKER_SCHEMA)
        connection.executescript(YANDEX_PLAYLIST_SCHEMA)
        connection.execute("INSERT INTO schema_meta(key, value) VALUES('schema_version', '3')")
        connection.executescript(
            f"""
            INSERT INTO artists(id, name, name_key, created_at) VALUES (1, 'Artist', 'artist', '{STAMP}');
            INSERT INTO works(id, work_key, canonical_title, created_at) VALUES (1, 'work', 'Song', '{STAMP}');
            INSERT INTO recordings(id, work_id, title, base_title, version_type, version_flags,
                version_key, confidence, created_at)
            VALUES (1, 1, 'Song', 'Song', 'original', '[]', 'song|artist|original|', 'strict', '{STAMP}');
            INSERT INTO files(id, recording_id, path, sha256, fingerprint, codec, duration,
                quality_rank, lossless, quality_label, status, imported_at)
            VALUES (1, 1, 'Artist/Song.flac', 'sha-worker', X'0100000002000000', 'flac', 1.0, 2, 1,
                'lossless_16_or_unknown', 'active', '{STAMP}');
            """
        )
        connection.commit()
    finally:
        connection.close()
    config = make_alembic_config(database_path)

    command.upgrade(config, "head")

    assert "duplicate_checks" in table_names(database_path)
    connection = sqlite3.connect(database_path)
    try:
        assert connection.execute("SELECT COUNT(*) FROM files WHERE sha256='sha-worker'").fetchone()[0] == 1
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0006_favorites_snapshot"
    finally:
        connection.close()


def test_downgrade_to_0002_removes_only_duplicate_checks(tmp_path):
    database_path = tmp_path / "downgrade.sqlite3"
    config = make_alembic_config(database_path)
    command.upgrade(config, "head")

    command.downgrade(config, "0002_catalog_v2")

    assert "duplicate_checks" not in table_names(database_path)
    assert "files" in table_names(database_path)
    connection = sqlite3.connect(database_path)
    try:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0002_catalog_v2"
    finally:
        connection.close()
