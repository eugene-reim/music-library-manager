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


def create_worker_catalog(database_path: Path, *, with_data: bool = True) -> None:
    connection = sqlite3.connect(database_path)
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.executescript(WORKER_SCHEMA)
        connection.executescript(YANDEX_PLAYLIST_SCHEMA)
        connection.execute(
            "INSERT INTO schema_meta(key, value) VALUES('schema_version', '2') "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
        )
        if not with_data:
            connection.commit()
            return
        connection.executescript(
            f"""
            INSERT INTO artists(id, name, name_key, musicbrainz_id, created_at)
            VALUES
              (1, 'Artist One', 'artist one', 'mb-artist-1', '{STAMP}'),
              (2, 'Album Artist', 'album artist', NULL, '{STAMP}');
            INSERT INTO works(id, work_key, canonical_title, created_at)
            VALUES (1, 'work key', 'Song', '{STAMP}');
            INSERT INTO recordings(id, work_id, title, base_title, version_type, version_flags,
                version_key, musicbrainz_id, isrc, duration, confidence, created_at)
            VALUES (1, 1, 'Song', 'Song', 'original', '[]', 'work key|original|',
                'mb-rec-1', 'ISRC1', 210.0, 'strict', '{STAMP}');
            INSERT INTO recording_artists(recording_id, artist_id, role, position)
            VALUES (1, 1, 'primary', 0);
            INSERT INTO releases(id, musicbrainz_id, title, release_type, release_date,
                compilation, album_artist_id, created_at)
            VALUES (1, 'mb-rel-1', 'Album', 'album', '2020', 0, 2, '{STAMP}');
            INSERT INTO release_tracks(release_id, recording_id, disc_number, track_number, title, duration)
            VALUES (1, 1, 1, 1, 'Song', 210.0);
            INSERT INTO files(id, recording_id, release_id, path, source_path, sha256, fingerprint,
                fingerprint_algorithm, codec, bitrate, sample_rate, bit_depth, duration, quality_rank,
                lossless, quality_label, status, source_type, source_url, imported_at, replaced_by_file_id)
            VALUES
              (1, 1, 1, 'Artist One/Album/01 Song.flac', NULL, 'sha-active', X'0100000002000000', 2,
               'flac', 1000000, 44100, 16, 210.0, 2, 1, 'lossless_16_or_unknown', 'active',
               'local', NULL, '{STAMP}', NULL),
              (2, 1, 1, 'Artist One/Album/01 Song (old).flac', NULL, 'sha-replaced', X'0300000004000000', 2,
               'flac', 900000, 44100, 16, 210.0, 2, 1, 'lossless_16_or_unknown', 'replaced',
               'local', NULL, '{STAMP}', 1);
            INSERT INTO sources(id, file_id, url, kind, notes, created_at)
            VALUES (1, 1, 'https://example.invalid/track', 'manual', 'existing source', '{STAMP}');
            INSERT INTO quality_upgrades(id, recording_id, current_file_id, desired_rank, status, note, created_at)
            VALUES (1, 1, 1, 2, 'pending', 'lossy file imported', '{STAMP}');
            INSERT INTO review_queue(id, inbox_path, quarantined_path, sha256, title, artist, album,
                reason, details_json, status, created_at, resolved_at, resolution_note)
            VALUES (1, 'inbox/a.flac', 'quarantine/metadata_review/a.flac', 'sha-review',
                'Review Song', 'Artist', 'Album', 'metadata_review', '{{}}', 'pending',
                '{STAMP}', NULL, NULL);
            INSERT INTO import_history(id, inbox_path, quarantined_path, sha256, outcome,
                recording_id, file_id, review_id, note, created_at)
            VALUES (1, 'inbox/a.flac', NULL, 'sha-active', 'imported', 1, 1, NULL, '{{}}', '{STAMP}');
            INSERT INTO manual_overrides(sha256, review_id, metadata_json, created_at, applied_at, applied_file_id)
            VALUES ('sha-review', 1, '{{"artist": "Artist"}}', '{STAMP}', NULL, NULL);
            INSERT INTO yandex_playlists(id, playlist_uuid, title, enabled, poll_interval_seconds,
                status, created_at, updated_at)
            VALUES (1, 'lk.test', 'Favorites', 1, 3600, 'active', '{STAMP}', '{STAMP}');
            INSERT INTO yandex_playlist_runs(id, playlist_id, status, started_at, heartbeat_at,
                finished_at, added_count, removed_count, moved_count, error_code, error_summary, snapshot_hash)
            VALUES
              (10, 1, 'succeeded', '{STAMP}', '{STAMP}', '{STAMP}', 2, 1, 3, NULL, NULL, 'hash-10'),
              (11, 1, 'failed', '{STAMP}', NULL, '{STAMP}', 0, 0, 0, 'stale_run', 'stale', NULL);
            INSERT INTO yandex_playlist_items(playlist_id, track_id, position, title, artists_json,
                album, duration_ms, album_id, isrc, available, present, first_seen_at, last_seen_at,
                removed_at, metadata_hash)
            VALUES
              (1, '101:201', 1, 'Present Track', '["Artist"]', 'Album', 200000, 'alb1', 'isrc1',
               1, 1, '{STAMP}', '{STAMP}', NULL, 'mh1'),
              (1, '102:202', 2, 'Review Track', '["Artist"]', 'Album', 200000, 'alb1', 'isrc2',
               1, 1, '{STAMP}', '{STAMP}', NULL, 'mh2'),
              (1, '103:203', 3, 'Removed Track', '["Artist"]', 'Album', 200000, 'alb1', 'isrc3',
               1, 0, '{STAMP}', '{STAMP}', '{STAMP}', 'mh3'),
              (1, '104:204', 4, 'Unavailable Track', '["Artist"]', 'Album', 200000, 'alb1', 'isrc4',
               0, 1, '{STAMP}', '{STAMP}', NULL, 'mh4');
            INSERT INTO yandex_playlist_acquisitions(id, playlist_id, track_id, status,
                source_url, quality_label, sha256, inbox_path, attempts, last_error_code,
                last_error_summary, created_at, updated_at)
            VALUES
              (1, 1, '101:201', 'exists', NULL, NULL, NULL, NULL, 0, NULL, NULL, '{STAMP}', '{STAMP}'),
              (2, 1, '102:202', 'review', NULL, NULL, NULL, NULL, 0, 'local_catalog_match_review',
               NULL, '{STAMP}', '{STAMP}'),
              (3, 1, '103:203', 'downloaded', 'https://example.invalid/removed', 'mp3_320',
               'sha-removed', 'removed.mp3', 1, NULL, NULL, '{STAMP}', '{STAMP}'),
              (4, 1, '104:204', 'restricted', NULL, NULL, NULL, NULL, 0, 'unavailable', NULL,
               '{STAMP}', '{STAMP}');
            INSERT INTO yandex_playlist_changes(id, playlist_id, run_id, track_id, change_type,
                old_position, new_position, details_json, created_at)
            VALUES (1, 1, 10, '101:201', 'added', NULL, 1, '{{}}', '{STAMP}');
            """
        )
        connection.commit()
    finally:
        connection.close()


def table_columns(database_path: Path, table: str) -> dict[str, dict]:
    engine = create_engine(f"sqlite:///{database_path.as_posix()}")
    try:
        return {column["name"]: column for column in inspect(engine).get_columns(table)}
    finally:
        engine.dispose()


def table_names(database_path: Path) -> set[str]:
    engine = create_engine(f"sqlite:///{database_path.as_posix()}")
    try:
        return set(inspect(engine).get_table_names())
    finally:
        engine.dispose()


def table_count(database_path: Path, table: str) -> int:
    connection = sqlite3.connect(database_path)
    try:
        return connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        connection.close()


def test_upgrade_head_creates_v2_domain_schema_on_fresh_database(tmp_path):
    database_path = tmp_path / "fresh.sqlite3"
    config = make_alembic_config(database_path)

    command.upgrade(config, "head")

    tables = table_names(database_path)
    expected_domain = {
        "artists",
        "works",
        "recordings",
        "recording_artists",
        "releases",
        "release_tracks",
        "files",
        "sources",
        "quality_upgrades",
        "review_queue",
        "import_history",
        "manual_overrides",
    }
    assert expected_domain.issubset(tables)
    connection = sqlite3.connect(database_path)
    try:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0006_favorites_snapshot"
        index_sql = {
            row[0]: row[1] or ""
            for row in connection.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
    finally:
        connection.close()
    assert "uq_files_one_active_per_recording" in index_sql
    assert "WHERE status = 'active'" in index_sql["uq_files_one_active_per_recording"]
    assert "uq_files_one_pending_replacement_per_recording" in index_sql
    assert "WHERE status = 'pending_replacement'" in index_sql["uq_files_one_pending_replacement_per_recording"]

    files_columns = table_columns(database_path, "files")
    assert files_columns["revision"]["nullable"] is False
    review_columns = table_columns(database_path, "review_queue")
    assert review_columns["revision"]["nullable"] is False
    quality_columns = table_columns(database_path, "quality_upgrades")
    assert quality_columns["revision"]["nullable"] is False
    assert "candidate_file_id" in quality_columns
    source_columns = table_columns(database_path, "sources")
    assert source_columns["file_id"]["nullable"] is True
    assert {"quality_upgrade_id", "sync_item_id", "provider", "format", "quality_label", "availability", "evidence_json"}.issubset(
        source_columns
    )


def test_existing_worker_catalog_migrates_and_old_worker_reads_data(tmp_path):
    database_path = tmp_path / "worker.sqlite3"
    create_worker_catalog(database_path)
    config = make_alembic_config(database_path)

    command.upgrade(config, "head")

    tables = table_names(database_path)
    assert {
        "artists",
        "works",
        "recordings",
        "releases",
        "files",
        "sources",
        "quality_upgrades",
        "review_queue",
        "import_history",
        "manual_overrides",
        "yandex_playlists",
        "yandex_playlist_items",
        "yandex_playlist_runs",
        "yandex_playlist_changes",
        "yandex_playlist_acquisitions",
    }.issubset(tables)
    assert table_count(database_path, "artists") == 2
    assert table_count(database_path, "files") == 2
    assert table_count(database_path, "sources") == 1
    assert table_count(database_path, "yandex_playlist_items") == 4

    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        source = connection.execute("SELECT * FROM sources WHERE id=1").fetchone()
        assert source["file_id"] == 1
        assert source["url"] == "https://example.invalid/track"
        assert source["kind"] == "manual"
        assert source["notes"] == "existing source"
        assert source["evidence_json"] == "{}"
        file_row = connection.execute("SELECT * FROM files WHERE id=1").fetchone()
        assert file_row["revision"] == 1
        assert file_row["sha256"] == "sha-active"
        review = connection.execute("SELECT * FROM review_queue WHERE id=1").fetchone()
        assert review["revision"] == 1
        assert review["title"] == "Review Song"
        upgrade_row = connection.execute("SELECT * FROM quality_upgrades WHERE id=1").fetchone()
        assert upgrade_row["revision"] == 1
        assert upgrade_row["candidate_file_id"] is None
    finally:
        connection.close()

    from catalog_core import CatalogDB

    db = CatalogDB(database_path)
    try:
        assert db.counts()["artists"] == 2
        assert db.counts()["files"] == 2
        assert db.pending_reviews()[0]["title"] == "Review Song"
        assert db.get_override("sha-review")["metadata"] == {"artist": "Artist"}
        assert len(db.active_fingerprints()) == 1
    finally:
        db.close()


def test_unique_active_and_pending_replacement_indexes_are_enforced(tmp_path):
    database_path = tmp_path / "constraints.sqlite3"
    config = make_alembic_config(database_path)
    command.upgrade(config, "head")
    connection = sqlite3.connect(database_path)
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        connection.executescript(
            f"""
            INSERT INTO artists(id, name, name_key, created_at) VALUES (1, 'A', 'a', '{STAMP}');
            INSERT INTO works(id, work_key, canonical_title, created_at) VALUES (1, 'w', 'W', '{STAMP}');
            INSERT INTO recordings(id, work_id, title, base_title, version_type, version_flags,
                version_key, confidence, created_at)
            VALUES (1, 1, 'T', 'T', 'original', '[]', 'vk', 'strict', '{STAMP}');
            INSERT INTO files(id, recording_id, path, sha256, fingerprint, codec, duration,
                quality_rank, lossless, quality_label, status, imported_at)
            VALUES (1, 1, 'library/a.flac', 'sha1', X'01', 'flac', 1.0, 2, 1, 'lossless_16_or_unknown',
                'active', '{STAMP}');
            """
        )
        connection.commit()
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO files(recording_id, path, sha256, fingerprint, codec, duration, "
                "quality_rank, lossless, quality_label, status, imported_at) "
                "VALUES(1, 'library/b.flac', 'sha2', X'02', 'flac', 1.0, 2, 1, 'lossless_16_or_unknown', "
                "'active', ?)",
                (STAMP,),
            )
        connection.rollback()
        connection.execute(
            "INSERT INTO files(recording_id, path, sha256, fingerprint, codec, duration, "
            "quality_rank, lossless, quality_label, status, imported_at) "
            "VALUES(1, 'quarantine/pending-replacement/c.flac', 'sha3', X'03', 'flac', 1.0, 1, 1, "
            "'lossless_24', 'pending_replacement', ?)",
            (STAMP,),
        )
        connection.commit()
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO files(recording_id, path, sha256, fingerprint, codec, duration, "
                "quality_rank, lossless, quality_label, status, imported_at) "
                "VALUES(1, 'quarantine/pending-replacement/d.flac', 'sha4', X'04', 'flac', 1.0, 1, 1, "
                "'lossless_24', 'pending_replacement', ?)",
                (STAMP,),
            )
        connection.rollback()
        connection.execute("UPDATE files SET status='replaced' WHERE id=1")
        connection.execute(
            "INSERT INTO files(recording_id, path, sha256, fingerprint, codec, duration, "
            "quality_rank, lossless, quality_label, status, imported_at) "
            "VALUES(1, 'library/e.flac', 'sha5', X'05', 'flac', 1.0, 1, 1, 'lossless_24', 'active', ?)",
            (STAMP,),
        )
        connection.commit()
    finally:
        connection.close()


def test_sources_can_link_to_quality_upgrade_and_reject_orphans(tmp_path):
    database_path = tmp_path / "sources.sqlite3"
    config = make_alembic_config(database_path)
    command.upgrade(config, "head")
    connection = sqlite3.connect(database_path)
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        connection.executescript(
            f"""
            INSERT INTO artists(id, name, name_key, created_at) VALUES (1, 'A', 'a', '{STAMP}');
            INSERT INTO works(id, work_key, canonical_title, created_at) VALUES (1, 'w', 'W', '{STAMP}');
            INSERT INTO recordings(id, work_id, title, base_title, version_type, version_flags,
                version_key, confidence, created_at)
            VALUES (1, 1, 'T', 'T', 'original', '[]', 'vk', 'strict', '{STAMP}');
            INSERT INTO files(id, recording_id, path, sha256, fingerprint, codec, duration,
                quality_rank, lossless, quality_label, status, imported_at)
            VALUES (1, 1, 'library/a.mp3', 'sha1', X'01', 'mp3', 1.0, 3, 0, 'lossy_320', 'active', '{STAMP}');
            INSERT INTO quality_upgrades(id, recording_id, current_file_id, desired_rank, status, created_at)
            VALUES (1, 1, 1, 2, 'pending', '{STAMP}');
            """
        )
        connection.execute(
            "INSERT INTO sources(quality_upgrade_id, url, kind, provider, format, availability, created_at) "
            "VALUES(1, 'https://example.invalid/flac', 'permitted', 'example', 'flac', 'available', ?)",
            (STAMP,),
        )
        connection.commit()
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO sources(url, created_at) VALUES('https://example.invalid/orphan', ?)",
                (STAMP,),
            )
        connection.rollback()
    finally:
        connection.close()


def test_legacy_yandex_data_maps_to_sync_tables_without_removing_old_tables(tmp_path):
    database_path = tmp_path / "sync.sqlite3"
    create_worker_catalog(database_path)
    config = make_alembic_config(database_path)

    command.upgrade(config, "head")

    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        runs = {
            row["id"]: dict(row)
            for row in connection.execute("SELECT * FROM sync_run ORDER BY id").fetchall()
        }
        assert set(runs) == {"legacy-playlist-run-10", "legacy-playlist-run-11"}
        first_run = runs["legacy-playlist-run-10"]
        assert first_run["connection_id"] == "default"
        assert first_run["playlist_uuid"] == "lk.test"
        assert first_run["status"] == "succeeded"
        assert first_run["started_at"] == STAMP
        assert first_run["finished_at"] == STAMP
        assert first_run["added_count"] == 2
        assert first_run["removed_count"] == 1
        assert first_run["moved_count"] == 3
        assert first_run["snapshot_hash"] == "hash-10"
        assert first_run["legacy_playlist_run_id"] == 10
        assert first_run["matched_count"] == 0
        assert first_run["missing_count"] == 0
        assert first_run["uncertain_count"] == 0
        failed_run = runs["legacy-playlist-run-11"]
        assert failed_run["status"] == "failed"
        assert failed_run["error_code"] == "stale_run"
        assert failed_run["error_summary"] == "stale"

        items = {
            row["track_id"]: dict(row)
            for row in connection.execute("SELECT * FROM sync_item ORDER BY track_id").fetchall()
        }
        assert set(items) == {"101:201", "102:202", "103:203", "104:204"}
        present = items["101:201"]
        assert present["status"] == "present"
        assert present["run_id"] is None
        assert present["connection_id"] == "default"
        assert present["playlist_uuid"] == "lk.test"
        assert present["legacy_playlist_id"] == 1
        assert present["title"] == "Present Track"
        assert present["artists_json"] == '["Artist"]'
        assert present["album"] == "Album"
        assert present["duration_ms"] == 200000
        assert present["album_id"] == "alb1"
        assert present["isrc"] == "isrc1"
        assert present["position"] == 1
        assert present["available"] == 1
        assert present["first_seen_at"] == STAMP
        assert present["last_seen_at"] == STAMP
        assert present["metadata_hash"] == "mh1"
        assert items["102:202"]["status"] == "uncertain_match"
        assert items["103:203"]["status"] == "removed_from_favorites"
        assert items["104:204"]["status"] == "source_unavailable"

        assert connection.execute("SELECT COUNT(*) FROM yandex_playlist_items").fetchone()[0] == 4
        assert connection.execute("SELECT COUNT(*) FROM yandex_playlist_runs").fetchone()[0] == 2
        assert connection.execute("SELECT COUNT(*) FROM yandex_playlist_changes").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM yandex_playlist_acquisitions").fetchone()[0] == 4
        old_item = connection.execute(
            "SELECT title, metadata_hash FROM yandex_playlist_items WHERE track_id='101:201'"
        ).fetchone()
        assert old_item["title"] == "Present Track"
        assert old_item["metadata_hash"] == "mh1"
    finally:
        connection.close()


def test_sync_tables_enforce_status_and_uniqueness_constraints(tmp_path):
    database_path = tmp_path / "sync-constraints.sqlite3"
    config = make_alembic_config(database_path)
    command.upgrade(config, "head")
    connection = sqlite3.connect(database_path)
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO sync_run(id, status, started_at, created_at) VALUES('bad', 'unknown', ?, ?)",
                (STAMP, STAMP),
            )
        connection.rollback()
        connection.execute(
            "INSERT INTO sync_run(id, connection_id, status, started_at, created_at) "
            "VALUES('run-1', 'default', 'running', ?, ?)",
            (STAMP, STAMP),
        )
        connection.commit()
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO sync_item(run_id, track_id, status, created_at) "
                "VALUES('run-1', 't1', 'invalid', ?)",
                (STAMP,),
            )
        connection.rollback()
        connection.execute(
            "INSERT INTO sync_item(run_id, track_id, status, created_at) "
            "VALUES('run-1', 't1', 'missing', ?)",
            (STAMP,),
        )
        connection.commit()
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO sync_item(run_id, track_id, status, created_at) "
                "VALUES('run-1', 't1', 'missing', ?)",
                (STAMP,),
            )
        connection.rollback()
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO sync_item(track_id, status, created_at) VALUES('t2', 'missing', ?)",
                (STAMP,),
            )
        connection.rollback()
        connection.execute(
            "INSERT INTO sync_item(playlist_uuid, track_id, status, created_at) "
            "VALUES('lk.test', 't2', 'missing', ?)",
            (STAMP,),
        )
        connection.commit()
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO sync_item(playlist_uuid, track_id, status, created_at) "
                "VALUES('lk.test', 't2', 'missing', ?)",
                (STAMP,),
            )
        connection.rollback()
    finally:
        connection.close()


def test_downgrade_fresh_v2_returns_to_baseline_artists_only(tmp_path):
    database_path = tmp_path / "fresh-downgrade.sqlite3"
    config = make_alembic_config(database_path)
    command.upgrade(config, "head")

    command.downgrade(config, "0001_initial")

    tables = table_names(database_path)
    assert tables == {"artists", "alembic_version"}
    connection = sqlite3.connect(database_path)
    try:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0001_initial"
    finally:
        connection.close()


def test_downgrade_worker_catalog_restores_old_shape_and_keeps_data(tmp_path):
    database_path = tmp_path / "worker-downgrade.sqlite3"
    create_worker_catalog(database_path)
    config = make_alembic_config(database_path)
    command.upgrade(config, "head")

    command.downgrade(config, "0001_initial")

    tables = table_names(database_path)
    assert {"artists", "works", "recordings", "files", "sources", "quality_upgrades", "review_queue"} .issubset(tables)
    assert {"sync_run", "sync_item"}.isdisjoint(tables)
    assert {"yandex_playlists", "yandex_playlist_items", "yandex_playlist_runs"}.issubset(tables)
    assert table_columns(database_path, "sources").keys() == {
        "id",
        "file_id",
        "url",
        "kind",
        "notes",
        "created_at",
    }
    assert table_columns(database_path, "sources")["file_id"]["nullable"] is False
    assert "revision" not in table_columns(database_path, "files")
    assert "revision" not in table_columns(database_path, "review_queue")
    assert "revision" not in table_columns(database_path, "quality_upgrades")
    assert "candidate_file_id" not in table_columns(database_path, "quality_upgrades")
    assert table_count(database_path, "files") == 2
    assert table_count(database_path, "sources") == 1
    assert table_count(database_path, "yandex_playlist_items") == 4

    from catalog_core import CatalogDB

    db = CatalogDB(database_path)
    try:
        assert db.counts()["artists"] == 2
        assert db.pending_reviews()[0]["title"] == "Review Song"
        assert db.get_override("sha-review")["metadata"] == {"artist": "Artist"}
    finally:
        db.close()


def test_downgrade_refuses_sources_without_file_id_before_changing_schema(tmp_path):
    database_path = tmp_path / "worker-orphan-source.sqlite3"
    create_worker_catalog(database_path)
    config = make_alembic_config(database_path)
    command.upgrade(config, "head")
    connection = sqlite3.connect(database_path)
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        connection.execute(
            "INSERT INTO sources(quality_upgrade_id, url, kind, created_at) "
            "VALUES(1, 'https://example.invalid/candidate', 'permitted', ?)",
            (STAMP,),
        )
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(RuntimeError, match="without file_id"):
        command.downgrade(config, "0001_initial")

    connection = sqlite3.connect(database_path)
    try:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0002_catalog_v2"
        assert connection.execute("SELECT COUNT(*) FROM sources WHERE file_id IS NULL").fetchone()[0] == 1
        assert connection.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='sync_run'"
        ).fetchone()[0] == 1
        assert connection.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='index' AND name='uq_files_one_active_per_recording'"
        ).fetchone()[0] == 1
    finally:
        connection.close()


def test_migration_refuses_duplicate_active_files_without_deleting_rows(tmp_path):
    database_path = tmp_path / "duplicates.sqlite3"
    connection = sqlite3.connect(database_path)
    try:
        connection.executescript(WORKER_SCHEMA)
        connection.executescript(YANDEX_PLAYLIST_SCHEMA)
        connection.executescript(
            f"""
            INSERT INTO schema_meta(key, value) VALUES('schema_version', '2');
            INSERT INTO artists(id, name, name_key, created_at) VALUES (1, 'A', 'a', '{STAMP}');
            INSERT INTO works(id, work_key, canonical_title, created_at) VALUES (1, 'w', 'W', '{STAMP}');
            INSERT INTO recordings(id, work_id, title, base_title, version_type, version_flags,
                version_key, confidence, created_at)
            VALUES (1, 1, 'T', 'T', 'original', '[]', 'vk', 'strict', '{STAMP}');
            INSERT INTO files(id, recording_id, path, sha256, fingerprint, codec, duration,
                quality_rank, lossless, quality_label, status, imported_at)
            VALUES
              (1, 1, 'library/a.flac', 'sha1', X'01', 'flac', 1.0, 2, 1, 'lossless', 'active', '{STAMP}'),
              (2, 1, 'library/b.flac', 'sha2', X'02', 'flac', 1.0, 2, 1, 'lossless', 'active', '{STAMP}');
            """
        )
        connection.commit()
    finally:
        connection.close()

    config = make_alembic_config(database_path)
    with pytest.raises(RuntimeError, match="multiple active files"):
        command.upgrade(config, "head")

    connection = sqlite3.connect(database_path)
    try:
        assert connection.execute("SELECT COUNT(*) FROM files WHERE status='active'").fetchone()[0] == 2
        indexes = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        assert "uq_files_one_active_per_recording" not in indexes
    finally:
        connection.close()
