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
SYNC_COLUMNS = {
    "match_confidence",
    "match_reason_code",
    "match_evidence_json",
    "matched_at",
    "match_invalidated_at",
}
REVIEW_COLUMNS = {"review_kind", "sync_item_id", "connection_id", "track_id"}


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


def table_names(database_path: Path) -> set[str]:
    connection = sqlite3.connect(database_path)
    try:
        return {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
    finally:
        connection.close()


def test_fresh_upgrade_head_creates_yandex_matching_schema(tmp_path):
    database_path = tmp_path / "fresh.sqlite3"
    command.upgrade(make_alembic_config(database_path), "head")

    assert SYNC_COLUMNS.issubset(columns(database_path, "sync_item"))
    assert REVIEW_COLUMNS.issubset(columns(database_path, "review_queue"))
    assert {"yandex_track_matches", "yandex_match_invalidations"}.issubset(
        table_names(database_path)
    )
    assert {"stable_recording_id", "stable_file_id", "candidate_pool_hash"}.issubset(
        columns(database_path, "yandex_track_matches")
    )
    indexes = index_sql(database_path)
    assert "uq_review_queue_active_yandex_match" in indexes
    review_definition = indexes["uq_review_queue_active_yandex_match"].lower()
    assert "unique" in review_definition
    assert "review_kind='yandex_match'" in review_definition.replace(" ", "")
    assert "statusin('pending','queued')" in review_definition.replace(" ", "")
    assert "idx_sync_item_match" in indexes
    connection = sqlite3.connect(database_path)
    try:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0007_yandex_matching"
    finally:
        connection.close()


def test_upgrade_from_0006_preserves_rows_and_enforces_new_constraints(tmp_path):
    database_path = tmp_path / "upgrade.sqlite3"
    config = make_alembic_config(database_path)
    command.upgrade(config, "0006_favorites_snapshot")
    connection = sqlite3.connect(database_path)
    try:
        connection.execute(
            "INSERT INTO sync_run(id, connection_id, playlist_uuid, status, started_at, finished_at, "
            "created_at, trigger_type, diff_json) VALUES('sync-old', 'default', NULL, 'succeeded', ?, ?, ?, 'manual', '{}')",
            (STAMP, STAMP, STAMP),
        )
        connection.execute(
            "INSERT INTO sync_item(run_id, connection_id, playlist_uuid, track_id, status, title, "
            "artists_json, created_at) VALUES('sync-old', 'default', NULL, '101:201', 'missing', 'Song', '[\"Artist\"]', ?)",
            (STAMP,),
        )
        connection.execute(
            "INSERT INTO review_queue(id, inbox_path, quarantined_path, sha256, title, artist, album, "
            "reason, details_json, status, created_at) VALUES(1, 'inbox/a.flac', 'quarantine/a.flac', "
            "'sha-old', 'Song', 'Artist', 'Album', 'metadata_review', '{}', 'pending', ?)",
            (STAMP,),
        )
        connection.commit()
    finally:
        connection.close()

    command.upgrade(config, "head")

    assert SYNC_COLUMNS.issubset(columns(database_path, "sync_item"))
    assert REVIEW_COLUMNS.issubset(columns(database_path, "review_queue"))
    connection = sqlite3.connect(database_path)
    try:
        item = connection.execute(
            "SELECT track_id, status, match_confidence, match_reason_code, match_evidence_json, "
            "matched_at, match_invalidated_at FROM sync_item WHERE run_id='sync-old'"
        ).fetchone()
        assert item == ("101:201", "missing", None, None, "{}", None, None)
        review = connection.execute(
            "SELECT review_kind, sync_item_id, connection_id, track_id FROM review_queue WHERE id=1"
        ).fetchone()
        assert review == ("file", None, None, None)
        connection.execute(
            "INSERT INTO yandex_track_matches(connection_id, track_id, status, match_confidence, "
            "match_reason_code, match_evidence_json, created_at, updated_at) "
            "VALUES('default', '101:201', 'present', 'high', 'metadata_exact', '{}', ?, ?)",
            (STAMP, STAMP),
        )
        connection.execute(
            "INSERT INTO yandex_match_invalidations(connection_id, track_id, recording_id, created_at) "
            "VALUES('default', '101:201', 1, ?)",
            (STAMP,),
        )
        connection.execute(
            "INSERT INTO review_queue(review_kind, connection_id, track_id, reason, details_json, status, created_at) "
            "VALUES('yandex_match', 'default', '101:201', 'yandex_match_review', '{}', 'pending', ?)",
            (STAMP,),
        )
        connection.commit()
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO yandex_track_matches(connection_id, track_id, status, match_evidence_json, created_at, updated_at) "
                "VALUES('default', '101:201', 'missing', '{}', ?, ?)",
                (STAMP, STAMP),
            )
        connection.rollback()
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO yandex_match_invalidations(connection_id, track_id, recording_id, created_at) "
                "VALUES('default', '101:201', 1, ?)",
                (STAMP,),
            )
        connection.rollback()
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO review_queue(review_kind, connection_id, track_id, reason, details_json, status, created_at) "
                "VALUES('yandex_match', 'default', '101:201', 'another_reason', '{}', 'pending', ?)",
                (STAMP,),
            )
        connection.rollback()
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0007_yandex_matching"
    finally:
        connection.close()


def test_downgrade_to_0006_drops_only_matching_additions(tmp_path):
    database_path = tmp_path / "downgrade.sqlite3"
    config = make_alembic_config(database_path)
    command.upgrade(config, "head")
    connection = sqlite3.connect(database_path)
    try:
        connection.execute(
            "INSERT INTO sync_item(run_id, connection_id, playlist_uuid, track_id, status, title, "
            "artists_json, created_at, match_confidence, match_evidence_json) "
            "VALUES(NULL, 'default', 'pl-1', '101:201', 'missing', 'Song', '[\"Artist\"]', ?, 'low', '{}')",
            (STAMP,),
        )
        connection.execute(
            "INSERT INTO review_queue(review_kind, connection_id, track_id, reason, details_json, status, created_at) "
            "VALUES('yandex_match', 'default', '101:201', 'yandex_match_review', '{}', 'pending', ?)",
            (STAMP,),
        )
        connection.execute(
            "INSERT INTO yandex_track_matches(connection_id, track_id, status, match_evidence_json, created_at, updated_at) "
            "VALUES('default', '101:201', 'present', '{}', ?, ?)",
            (STAMP, STAMP),
        )
        connection.execute(
            "INSERT INTO yandex_match_invalidations(connection_id, track_id, recording_id, created_at) "
            "VALUES('default', '101:201', 1, ?)",
            (STAMP,),
        )
        connection.commit()
    finally:
        connection.close()

    command.downgrade(config, "0006_favorites_snapshot")

    assert SYNC_COLUMNS.isdisjoint(columns(database_path, "sync_item"))
    assert REVIEW_COLUMNS.isdisjoint(columns(database_path, "review_queue"))
    assert {"yandex_track_matches", "yandex_match_invalidations"}.isdisjoint(
        table_names(database_path)
    )
    indexes = index_sql(database_path)
    assert "uq_review_queue_active_yandex_match" not in indexes
    assert "idx_sync_item_match" not in indexes
    connection = sqlite3.connect(database_path)
    try:
        assert connection.execute(
            "SELECT track_id, status FROM sync_item WHERE connection_id='default'"
        ).fetchone() == ("101:201", "missing")
        assert connection.execute(
            "SELECT reason, status FROM review_queue"
        ).fetchone() == ("yandex_match_review", "pending")
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0006_favorites_snapshot"
    finally:
        connection.close()


def test_worker_catalog_reports_schema_version_8_and_upgrades_v7(tmp_path):
    database_path = tmp_path / "worker-v7.sqlite3"
    db = CatalogDB(database_path)
    try:
        assert SCHEMA_VERSION == 8
        assert db._schema_version() == 8
        assert SYNC_COLUMNS.issubset(columns(database_path, "sync_item"))
        assert REVIEW_COLUMNS.issubset(columns(database_path, "review_queue"))
        assert {"yandex_track_matches", "yandex_match_invalidations"}.issubset(table_names(database_path))
        assert {"stable_recording_id", "stable_file_id", "candidate_pool_hash"}.issubset(
            columns(database_path, "yandex_track_matches")
        )
        assert "uq_review_queue_active_yandex_match" in index_sql(database_path)
        assert "idx_sync_item_match" in index_sql(database_path)
    finally:
        db.close()

    connection = sqlite3.connect(database_path)
    try:
        connection.execute("DROP INDEX IF EXISTS uq_review_queue_active_yandex_match")
        connection.execute("DROP INDEX IF EXISTS idx_review_queue_yandex_match")
        connection.execute("DROP INDEX IF EXISTS idx_sync_item_match")
        connection.execute("DROP TABLE IF EXISTS yandex_match_invalidations")
        connection.execute("DROP TABLE IF EXISTS yandex_track_matches")
        existing_sync = {row[1] for row in connection.execute("PRAGMA table_info(sync_item)")}
        for column in ("match_invalidated_at", "matched_at", "match_evidence_json", "match_reason_code", "match_confidence"):
            if column in existing_sync:
                connection.execute(f"ALTER TABLE sync_item DROP COLUMN {column}")
        existing_review = {row[1] for row in connection.execute("PRAGMA table_info(review_queue)")}
        for column in ("track_id", "connection_id", "sync_item_id", "review_kind"):
            if column in existing_review:
                connection.execute(f"ALTER TABLE review_queue DROP COLUMN {column}")
        connection.execute(
            "INSERT INTO sync_item(run_id, connection_id, playlist_uuid, track_id, status, title, "
            "artists_json, created_at) VALUES(NULL, 'default', 'pl-1', '101:201', 'missing', 'Song', '[\"Artist\"]', ?)",
            (STAMP,),
        )
        connection.execute(
            "INSERT INTO review_queue(id, title, artist, album, reason, details_json, status, created_at) "
            "VALUES(2, 'Song', 'Artist', 'Album', 'metadata_review', '{}', 'pending', ?)",
            (STAMP,),
        )
        connection.execute("UPDATE schema_meta SET value='7' WHERE key='schema_version'")
        connection.commit()
    finally:
        connection.close()

    migrated = CatalogDB(database_path)
    try:
        assert migrated._schema_version() == 8
        assert SYNC_COLUMNS.issubset(columns(database_path, "sync_item"))
        assert REVIEW_COLUMNS.issubset(columns(database_path, "review_queue"))
        assert "uq_review_queue_active_yandex_match" in index_sql(database_path)
        assert "idx_sync_item_match" in index_sql(database_path)
        item = migrated.conn.execute(
            "SELECT match_confidence, match_evidence_json FROM sync_item WHERE connection_id='default'"
        ).fetchone()
        assert tuple(item) == (None, "{}")
        review = migrated.conn.execute(
            "SELECT review_kind FROM review_queue WHERE id=2"
        ).fetchone()
        assert review["review_kind"] == "file"
    finally:
        migrated.close()
