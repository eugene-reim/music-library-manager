import tempfile
import unittest
from pathlib import Path

from catalog_core import CatalogDB, classify_version, make_version_key, primary_artist_name


class PrimaryArtistTests(unittest.TestCase):
    def test_prefers_primary_role_over_featured_role(self):
        metadata = {
            "artist_display": "Featured, Main",
            "artists": [
                {"name": "Featured", "role": "featured"},
                {"name": "Main", "role": "primary"},
            ],
        }
        self.assertEqual(primary_artist_name(metadata), "Main")

    def test_uses_first_named_artist_without_role(self):
        metadata = {"artists": [{"name": "First", "role": None}, {"name": "Second", "role": "composer"}]}
        self.assertEqual(primary_artist_name(metadata), "First")

    def test_falls_back_to_first_split_display_artist(self):
        self.assertEqual(primary_artist_name({"artist_display": "Artist A, Artist B"}), "Artist A")
        self.assertEqual(primary_artist_name("Artist A feat. Artist B"), "Artist A")
        self.assertEqual(primary_artist_name("Solo Artist"), "Solo Artist")


class VersionKeyTests(unittest.TestCase):
    def test_key_includes_base_title_primary_artist_type_and_sorted_flags(self):
        version = {
            "base_title": "Песня",
            "version_type": "slowed",
            "flags": ["slowed", "acoustic"],
        }
        key = make_version_key({"artist_display": "Artist A, Artist B"}, version)
        self.assertEqual(key, "песня|artist a|slowed|acoustic,slowed")

    def test_key_uses_primary_artist_metadata_and_ignores_flag_order(self):
        version = {"base_title": "Song", "version_type": "remix", "flags": ["remix", "cover"]}
        metadata = {
            "artist_display": "Featured, Main",
            "albumartist": "Various Artists",
            "artists": [
                {"name": "Featured", "role": "featured"},
                {"name": "Main", "role": "primary"},
            ],
        }
        self.assertEqual(make_version_key(metadata, version), "song|main|remix|cover,remix")


class CatalogVersionKeyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = CatalogDB(Path(self.tmp.name) / "catalog.sqlite3")
        self.addCleanup(self.db.close)

    def test_record_import_uses_primary_artist_for_work_and_version_key(self):
        meta = {
            "title": "Song (Remix)",
            "base_title": "Song",
            "artist_display": "Artist A, Artist B",
            "albumartist": "Various Artists",
            "album": None,
            "release_date": None,
            "release_type": None,
            "compilation": False,
            "mb_recording_id": None,
            "mb_release_id": None,
            "mb_releasegroupid": None,
            "isrc": None,
            "track": None,
            "disc": None,
            "artists": [
                {"name": "Artist A", "role": "primary", "musicbrainz_id": None},
                {"name": "Artist B", "role": "featured", "musicbrainz_id": None},
            ],
        }
        version = classify_version("Song (Remix)")
        file_info = {
            "path": "Artist A/Song (Remix).flac",
            "source_path": "inbox/Song (Remix).flac",
            "sha256": "sha-version-key",
            "fingerprint": b"\x01\x00\x00\x00" * 100,
            "codec": "flac",
            "bitrate": 1000000,
            "sample_rate": 44100,
            "bit_depth": 16,
            "duration": 200.0,
            "quality_rank": 2,
            "lossless": True,
            "quality_label": "lossless_16_or_unknown",
            "source_type": "test",
            "source_url": None,
        }

        ids = self.db.record_import(meta, version, file_info, confidence="musicbrainz_exact")

        expected = "song|artist a|remix|remix"
        self.assertEqual(ids["version_key"], expected)
        self.assertEqual(make_version_key(meta, version), expected)
        recording = self.db.conn.execute("SELECT version_key FROM recordings WHERE id=?", (ids["recording_id"],)).fetchone()
        self.assertEqual(recording["version_key"], expected)
        work = self.db.conn.execute("SELECT work_key FROM works WHERE id=?", (ids["work_id"],)).fetchone()
        self.assertEqual(work["work_key"], "song|artist a")
        collision = self.db.active_version_key_exists(expected)
        self.assertIsNotNone(collision)
        self.assertEqual(collision["recording_id"], ids["recording_id"])


if __name__ == "__main__":
    unittest.main()
