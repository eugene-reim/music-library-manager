import sqlite3
import tempfile
import unittest
from pathlib import Path

from catalog_core import CatalogDB, SCHEMA


class MigrationTests(unittest.TestCase):
    def test_migrates_existing_v1_database_without_losing_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "catalog.sqlite3"
            conn = sqlite3.connect(path)
            conn.executescript(SCHEMA)
            conn.execute("INSERT INTO schema_meta(key, value) VALUES('schema_version', '1')")
            conn.execute(
                "INSERT INTO artists(name, name_key, created_at) VALUES(?, ?, ?)",
                ("Existing Artist", "existing artist", "2026-01-01T00:00:00+00:00"),
            )
            conn.commit()
            conn.close()

            db = CatalogDB(path)
            try:
                version = db.conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()[0]
                tables = {row[0] for row in db.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                artist_count = db.conn.execute("SELECT COUNT(*) FROM artists").fetchone()[0]
            finally:
                db.close()

            self.assertEqual(version, "2")
            self.assertEqual(artist_count, 1)
            self.assertTrue({
                "yandex_playlists",
                "yandex_playlist_items",
                "yandex_playlist_runs",
                "yandex_playlist_changes",
                "yandex_playlist_acquisitions",
            }.issubset(tables))
