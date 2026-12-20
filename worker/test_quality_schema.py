import sqlite3
import tempfile
import unittest
from pathlib import Path

from catalog_core import CatalogDB


def columns(db_path, table):
    conn = sqlite3.connect(db_path)
    try:
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    finally:
        conn.close()


class WorkerSchemaQualityColumnsTests(unittest.TestCase):
    def test_fresh_worker_catalog_has_quality_upgrade_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "catalog.sqlite3"
            db = CatalogDB(path)
            try:
                version = db.conn.execute(
                    "SELECT value FROM schema_meta WHERE key='schema_version'"
                ).fetchone()[0]
            finally:
                db.close()
            self.assertEqual(version, "8")
            self.assertIn("revision", columns(path, "files"))
            self.assertIn("revision", columns(path, "review_queue"))
            self.assertTrue({"candidate_file_id", "revision"}.issubset(columns(path, "quality_upgrades")))
            self.assertIn("quality_upgrade_id", columns(path, "sources"))

    def test_existing_v3_worker_catalog_gets_quality_columns_without_data_loss(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.sqlite3"
            conn = sqlite3.connect(path)
            try:
                conn.executescript(
                    """
                    CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                    INSERT INTO schema_meta(key, value) VALUES('schema_version', '3');
                    CREATE TABLE artists (
                        id INTEGER PRIMARY KEY, name TEXT NOT NULL, name_key TEXT NOT NULL,
                        musicbrainz_id TEXT, created_at TEXT NOT NULL, UNIQUE(name_key)
                    );
                    CREATE TABLE works (
                        id INTEGER PRIMARY KEY, work_key TEXT NOT NULL UNIQUE,
                        canonical_title TEXT NOT NULL, created_at TEXT NOT NULL
                    );
                    CREATE TABLE recordings (
                        id INTEGER PRIMARY KEY, work_id INTEGER NOT NULL, title TEXT NOT NULL,
                        base_title TEXT NOT NULL, version_type TEXT NOT NULL,
                        version_flags TEXT NOT NULL DEFAULT '[]', version_key TEXT NOT NULL,
                        musicbrainz_id TEXT, isrc TEXT, duration REAL,
                        confidence TEXT NOT NULL, created_at TEXT NOT NULL
                    );
                    CREATE TABLE files (
                        id INTEGER PRIMARY KEY, recording_id INTEGER NOT NULL, release_id INTEGER,
                        path TEXT NOT NULL UNIQUE, source_path TEXT, sha256 TEXT NOT NULL UNIQUE,
                        fingerprint BLOB NOT NULL, fingerprint_algorithm INTEGER NOT NULL DEFAULT 2,
                        codec TEXT NOT NULL, bitrate INTEGER, sample_rate INTEGER, bit_depth INTEGER,
                        duration REAL NOT NULL, quality_rank INTEGER NOT NULL, lossless INTEGER NOT NULL,
                        quality_label TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active',
                        source_type TEXT, source_url TEXT, imported_at TEXT NOT NULL,
                        replaced_by_file_id INTEGER
                    );
                    CREATE TABLE sources (
                        id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL, url TEXT, kind TEXT,
                        notes TEXT, created_at TEXT NOT NULL
                    );
                    CREATE TABLE quality_upgrades (
                        id INTEGER PRIMARY KEY, recording_id INTEGER NOT NULL,
                        current_file_id INTEGER NOT NULL, desired_rank INTEGER NOT NULL,
                        status TEXT NOT NULL DEFAULT 'pending', note TEXT, created_at TEXT NOT NULL,
                        UNIQUE(recording_id, current_file_id)
                    );
                    CREATE TABLE review_queue (
                        id INTEGER PRIMARY KEY, inbox_path TEXT, quarantined_path TEXT,
                        sha256 TEXT, title TEXT, artist TEXT, album TEXT, reason TEXT NOT NULL,
                        details_json TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                        created_at TEXT NOT NULL, resolved_at TEXT, resolution_note TEXT
                    );
                    INSERT INTO artists(id, name, name_key, created_at)
                    VALUES(1, 'Artist', 'artist', '2026-01-01T00:00:00+00:00');
                    INSERT INTO works(id, work_key, canonical_title, created_at)
                    VALUES(1, 'work', 'Song', '2026-01-01T00:00:00+00:00');
                    INSERT INTO recordings(id, work_id, title, base_title, version_type,
                        version_flags, version_key, confidence, created_at)
                    VALUES(1, 1, 'Song', 'Song', 'original', '[]', 'song|artist|original|',
                        'strict', '2026-01-01T00:00:00+00:00');
                    INSERT INTO files(id, recording_id, path, sha256, fingerprint, codec,
                        duration, quality_rank, lossless, quality_label, status, imported_at)
                    VALUES(1, 1, 'Artist/Song.mp3', 'sha-one', X'0100000002000000', 'mp3',
                        200.0, 3, 0, 'lossy_320', 'active', '2026-01-01T00:00:00+00:00');
                    INSERT INTO sources(id, file_id, url, kind, created_at)
                    VALUES(1, 1, 'https://example.invalid/song', 'yandex', '2026-01-01T00:00:00+00:00');
                    INSERT INTO quality_upgrades(id, recording_id, current_file_id, desired_rank,
                        status, created_at)
                    VALUES(1, 1, 1, 2, 'pending', '2026-01-01T00:00:00+00:00');
                    """
                )
                conn.commit()
            finally:
                conn.close()

            db = CatalogDB(path)
            try:
                version = db.conn.execute(
                    "SELECT value FROM schema_meta WHERE key='schema_version'"
                ).fetchone()[0]
                file_count = db.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
                source = db.conn.execute("SELECT file_id, url FROM sources WHERE id=1").fetchone()
                upgrade = db.conn.execute("SELECT status, candidate_file_id, revision FROM quality_upgrades WHERE id=1").fetchone()
            finally:
                db.close()

            self.assertEqual(version, "8")
            self.assertEqual(file_count, 1)
            self.assertEqual((source["file_id"], source["url"]), (1, "https://example.invalid/song"))
            self.assertEqual(upgrade["status"], "pending")
            self.assertIsNone(upgrade["candidate_file_id"])
            self.assertEqual(upgrade["revision"], 1)
            self.assertTrue({"candidate_file_id", "revision"}.issubset(columns(path, "quality_upgrades")))
            self.assertIn("quality_upgrade_id", columns(path, "sources"))
            self.assertIn("revision", columns(path, "files"))
            self.assertIn("revision", columns(path, "review_queue"))


if __name__ == "__main__":
    unittest.main()
