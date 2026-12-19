import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import watch_inbox
from catalog_core import CatalogDB, classify_version
from duplicate_store import list_duplicate_checks


class RecomputeCliTests(unittest.TestCase):
    def test_recompute_duplicates_cli_reports_and_persists_existing_duplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inbox = root / "inbox"
            library = root / "library"
            quarantine = root / "quarantine"
            database_dir = root / "database"
            config_dir = root / "config"
            for directory in (inbox, library, quarantine, database_dir, config_dir):
                directory.mkdir(parents=True, exist_ok=True)
            patches = [
                mock.patch.object(watch_inbox, "INBOX", inbox),
                mock.patch.object(watch_inbox, "LIBRARY", library),
                mock.patch.object(watch_inbox, "QUARANTINE", quarantine),
                mock.patch.object(watch_inbox, "DATABASE_DIR", database_dir),
                mock.patch.object(watch_inbox, "CONFIG_DIR", config_dir),
            ]
            for patcher in patches:
                patcher.start()
                self.addCleanup(patcher.stop)
            db = CatalogDB(database_dir / "catalog.sqlite3")
            try:
                for index, title in enumerate(("Song", "Song (Live)"), start=1):
                    meta = {
                        "title": title,
                        "artist_display": "Artist",
                        "artists": [{"name": "Artist", "role": "primary", "musicbrainz_id": None}],
                        "album": None,
                        "albumartist": None,
                        "release_date": None,
                        "release_type": None,
                        "compilation": False,
                        "mb_recording_id": f"mb-{index}",
                        "mb_release_id": None,
                        "mb_releasegroupid": None,
                        "isrc": None,
                        "track": None,
                        "disc": None,
                    }
                    file_info = {
                        "path": f"Artist/{title}.flac",
                        "source_path": f"Artist/{title}.flac",
                        "sha256": f"sha-{index}",
                        "fingerprint": b"\x01\x00\x00\x00" * 100,
                        "codec": "flac",
                        "bitrate": 1000000,
                        "sample_rate": 44100,
                        "bit_depth": 16,
                        "duration": 200.0,
                        "quality_rank": 2,
                        "lossless": True,
                        "quality_label": "lossless_16_or_unknown",
                        "source_type": "existing_library",
                        "source_url": None,
                    }
                    db.record_import(meta, classify_version(title), file_info, confidence="seeded_library")
            finally:
                db.close()

            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                exit_code = watch_inbox.main(["--recompute-duplicates"])

            self.assertEqual(exit_code, 0)
            results = json.loads(output.getvalue())
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0]["decision"], "review_similar_version")
            db = CatalogDB(database_dir / "catalog.sqlite3")
            try:
                rows = list_duplicate_checks(db, source="recompute")
            finally:
                db.close()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["decision"], "review_similar_version")

    def test_invalid_duplicate_configuration_fails_before_processing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inbox = root / "inbox"
            database_dir = root / "database"
            config_dir = root / "config"
            for directory in (root / "library", root / "quarantine", inbox, config_dir):
                directory.mkdir(parents=True, exist_ok=True)
            incoming = inbox / "Artist - Song.flac"
            incoming.write_bytes(b"audio")
            patches = [
                mock.patch.object(watch_inbox, "INBOX", inbox),
                mock.patch.object(watch_inbox, "LIBRARY", root / "library"),
                mock.patch.object(watch_inbox, "QUARANTINE", root / "quarantine"),
                mock.patch.object(watch_inbox, "DATABASE_DIR", database_dir),
                mock.patch.object(watch_inbox, "CONFIG_DIR", config_dir),
            ]
            for patcher in patches:
                patcher.start()
                self.addCleanup(patcher.stop)
            stderr = io.StringIO()
            with mock.patch.dict("os.environ", {"MUSIC_DUPLICATE_COVERAGE": "not-a-number"}):
                with contextlib.redirect_stderr(stderr):
                    exit_code = watch_inbox.main(["--recompute-duplicates"])

            self.assertEqual(exit_code, 2)
            self.assertIn("invalid duplicate configuration", stderr.getvalue())
            self.assertTrue(incoming.is_file())
            self.assertFalse((database_dir / "catalog.sqlite3").exists())


if __name__ == "__main__":
    unittest.main()
