import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import watch_inbox
from catalog_core import CatalogDB, classify_version


def make_candidate():
    return {
        "id": "rec-1",
        "title": "Song",
        "length": 200000,
        "artist-credit": [{"name": "Artist", "artist": {"id": "artist-1"}}],
        "isrcs": ["ISRC1"],
        "releases": [{
            "id": "rel-1",
            "title": "Album",
            "date": "2020-05-01",
            "release-group": {"id": "rg-1", "primary-type": "Album", "secondary-types": []},
            "media": [{
                "position": 1,
                "track": [{"title": "Song", "length": 200000, "number": "1"}],
            }],
        }],
    }


class WatchInboxVersionProtectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.inbox = root / "inbox"
        self.library = root / "library"
        self.quarantine = root / "quarantine"
        self.database_dir = root / "database"
        for directory in (self.inbox, self.library, self.quarantine, self.database_dir):
            directory.mkdir(parents=True, exist_ok=True)
        for name, value in (
            ("INBOX", self.inbox),
            ("LIBRARY", self.library),
            ("QUARANTINE", self.quarantine),
            ("DATABASE_DIR", self.database_dir),
        ):
            patcher = mock.patch.object(watch_inbox, name, new=value)
            self.addCleanup(patcher.stop)
            patcher.start()
        self.db = CatalogDB(self.database_dir / "catalog.sqlite3")
        self.addCleanup(self.db.close)
        self.digest = "a" * 64
        self.audio = {
            "stream": {
                "codec_name": "flac",
                "bits_per_raw_sample": "16",
                "sample_rate": "44100",
                "bit_rate": "1000000",
            },
            "duration": 200.0,
            "tags": {
                "artist": "Artist",
                "title": "Song",
                "album": "Album",
                "albumartist": "Artist",
                "track": "1/10",
                "disc": "1/1",
                "date": "2020",
            },
        }
        self._patch("validate_audio", side_effect=lambda path: self.audio)
        self._patch("fingerprint_audio", return_value=b"\x01\x00\x00\x00" * 100)
        self._patch("sha256_file", return_value=self.digest)
        self.path = self.inbox / "Artist - Song.flac"
        self.path.write_bytes(b"incoming-audio")
        self._patch("import_to_library", side_effect=AssertionError("protected variant must not import"))

    def _patch(self, name, **kwargs):
        patcher = mock.patch.object(watch_inbox, name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _process(self):
        with contextlib.redirect_stdout(io.StringIO()):
            watch_inbox.process_file(self.path, self.db)

    def _seed_existing(self, *, title="Song", fingerprint=None, sha256="b" * 64):
        meta = {
            "title": title,
            "artist_display": "Artist",
            "artists": [{"name": "Artist", "role": "primary", "musicbrainz_id": None}],
            "album": "Album",
            "albumartist": "Artist",
            "release_date": "2020-05-01",
            "release_type": "Album",
            "compilation": False,
            "mb_recording_id": "rec-existing",
            "mb_release_id": "rel-existing",
            "mb_releasegroupid": "rg-existing",
            "isrc": "ISRC-EXISTING",
            "track": 1,
            "disc": 1,
        }
        version = classify_version(title)
        file_info = {
            "path": "Artist/Album/01 Song.flac",
            "source_path": "Artist/Album/01 Song.flac",
            "sha256": sha256,
            "fingerprint": fingerprint or (b"\x01\x00\x00\x00" * 100),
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
        return self.db.record_import(meta, version, file_info, confidence="seeded_library")

    def test_similar_audio_with_different_version_key_creates_review_with_both_candidates(self):
        existing = self._seed_existing(title="Song")
        self.audio["tags"]["title"] = "Song (Live)"
        self.path = self.inbox / "Artist - Song (Live).flac"
        self.path.write_bytes(b"incoming-audio")

        self._process()

        self.assertFalse(self.path.exists())
        quarantined = self.quarantine / "review_similar_version" / self.path.name
        self.assertEqual(quarantined.read_bytes(), b"incoming-audio")
        row = self.db.conn.execute("SELECT * FROM review_queue").fetchone()
        self.assertEqual(row["reason"], "review_similar_version")
        self.assertEqual(row["status"], "pending")
        details = json.loads(row["details_json"])
        self.assertIn("existing", details)
        self.assertIn("incoming", details)
        self.assertEqual(details["existing"]["file_id"], existing["file_id"])
        self.assertEqual(details["existing"]["recording_id"], existing["recording_id"])
        self.assertEqual(details["existing"]["title"], "Song")
        self.assertEqual(details["existing"]["version_key"], "song|artist|original|")
        self.assertEqual(details["existing"]["version_type"], "original")
        self.assertEqual(details["incoming"]["title"], "Song (Live)")
        self.assertEqual(details["incoming"]["artist"], "Artist")
        self.assertEqual(details["incoming"]["version_type"], "live")
        self.assertEqual(details["incoming"]["version_flags"], ["live"])
        self.assertEqual(details["incoming"]["version_key"], "song|artist|live|live")
        self.assertNotEqual(details["existing"]["version_key"], details["incoming"]["version_key"])
        self.assertEqual(details["incoming"]["sha256"], self.digest)
        self.assertIn("duplicate_check", details)
        check = self.db.conn.execute("SELECT * FROM duplicate_checks ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(check["decision"], "review_similar_version")
        self.assertEqual(check["reason"], "similar_different_version")
        self.assertEqual(check["source"], "import")
        self.assertEqual(check["matched_file_id"], existing["file_id"])
        self.assertEqual(check["incoming_sha256"], self.digest)
        self.assertEqual(check["similarity"], 1.0)
        self.assertEqual(check["coverage"], 1.0)
        self.assertEqual(check["offset_frames"], 0)
        self.assertEqual(check["same_version"], 0)
        self.assertEqual(details["duplicate_check"]["check_id"], check["id"])
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 1)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM recordings").fetchone()[0], 1)
        active = self.db.conn.execute("SELECT status FROM files WHERE id=?", (existing["file_id"],)).fetchone()
        self.assertEqual(active["status"], "active")
        history = self.db.conn.execute("SELECT outcome FROM import_history ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(history["outcome"], "review_similar_version")

    def test_version_key_collision_creates_review_with_both_candidates_and_keeps_active_file(self):
        existing = self._seed_existing(title="Song", fingerprint=b"\xff\xff\xff\xff" * 100)
        self._patch("musicbrainz_lookup", return_value=[make_candidate()])

        self._process()

        self.assertFalse(self.path.exists())
        self.assertTrue((self.quarantine / "review_version_collision" / self.path.name).is_file())
        row = self.db.conn.execute("SELECT * FROM review_queue").fetchone()
        self.assertEqual(row["reason"], "review_version_collision")
        details = json.loads(row["details_json"])
        self.assertEqual(details["version_key"], "song|artist|original|")
        self.assertEqual(details["existing"]["file_id"], existing["file_id"])
        self.assertEqual(details["existing"]["recording_id"], existing["recording_id"])
        self.assertEqual(details["existing"]["path"], "Artist/Album/01 Song.flac")
        self.assertEqual(details["existing"]["version_key"], "song|artist|original|")
        self.assertEqual(details["existing"]["version_type"], "original")
        self.assertEqual(details["incoming"]["title"], "Song")
        self.assertEqual(details["incoming"]["artist"], "Artist")
        self.assertEqual(details["incoming"]["album"], "Album")
        self.assertEqual(details["incoming"]["version_type"], "original")
        self.assertEqual(details["incoming"]["version_flags"], [])
        self.assertEqual(details["incoming"]["version_key"], "song|artist|original|")
        self.assertEqual(details["incoming"]["sha256"], self.digest)
        self.assertEqual(details["metadata_decision"]["outcome"], "matched")
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 1)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM recordings").fetchone()[0], 1)
        active = self.db.conn.execute("SELECT status FROM files WHERE id=?", (existing["file_id"],)).fetchone()
        self.assertEqual(active["status"], "active")
        history = self.db.conn.execute("SELECT outcome FROM import_history ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(history["outcome"], "review_version_collision")


if __name__ == "__main__":
    unittest.main()
