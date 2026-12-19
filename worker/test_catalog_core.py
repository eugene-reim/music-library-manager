import sqlite3
import tempfile
import unittest
from pathlib import Path

import numpy as np

from catalog_core import (
    CatalogDB,
    classify_version,
    compare_fingerprints,
    quality_info,
    select_musicbrainz_candidate,
    split_artists,
)


class VersionTests(unittest.TestCase):
    def test_remix_suffix(self):
        result = classify_version("Shots - Broiler Remix")
        self.assertEqual(result["base_title"], "Shots")
        self.assertEqual(result["version_type"], "remix")
        self.assertIn("remix", result["flags"])

    def test_slowed_and_reverb(self):
        result = classify_version("EMPTY FUNK (Slowed + Reverb)")
        self.assertEqual(result["base_title"], "EMPTY FUNK")
        self.assertEqual(result["version_type"], "slowed")
        self.assertIn("slowed", result["flags"])

    def test_acoustic_slowed_keeps_both_flags(self):
        result = classify_version("Where's My Love (Acoustic) (Slowed Down)")
        self.assertEqual(result["base_title"], "Where's My Love")
        self.assertEqual(result["version_type"], "slowed")
        self.assertTrue({"acoustic", "slowed"}.issubset(set(result["flags"])))

    def test_live_word_in_normal_title_is_not_live_version(self):
        result = classify_version("Live Fast")
        self.assertEqual(result["version_type"], "original")
        self.assertEqual(result["flags"], [])

    def test_explicit_live_version_is_detected(self):
        result = classify_version("Song (Live at Wembley)")
        self.assertEqual(result["version_type"], "live")
        self.assertIn("live", result["flags"])

    def test_original_has_no_version_flags(self):
        result = classify_version("Ark")
        self.assertEqual(result["base_title"], "Ark")
        self.assertEqual(result["version_type"], "original")
        self.assertEqual(result["flags"], [])


class ArtistTests(unittest.TestCase):
    def test_splits_common_credit_separators(self):
        self.assertEqual(split_artists("Rival/Cadmium/Jon Becker"), ["Rival", "Cadmium", "Jon Becker"])
        self.assertEqual(split_artists("W&W and AXMO"), ["W&W", "AXMO"])
        self.assertEqual(split_artists("Artist A, Artist B feat. Artist C"), ["Artist A", "Artist B", "Artist C"])


class QualityTests(unittest.TestCase):
    def test_flac_24(self):
        info = quality_info({"codec_name": "flac", "bits_per_raw_sample": "24", "sample_rate": "48000"})
        self.assertTrue(info["lossless"])
        self.assertEqual(info["quality_rank"], 1)
        self.assertEqual(info["bit_depth"], 24)

    def test_flac_16(self):
        info = quality_info({"codec_name": "flac", "bits_per_raw_sample": "16", "sample_rate": "44100"})
        self.assertEqual(info["quality_rank"], 2)

    def test_mp3_320_and_lower(self):
        self.assertEqual(quality_info({"codec_name": "mp3", "bit_rate": "320000"})["quality_rank"], 3)
        self.assertEqual(quality_info({"codec_name": "mp3", "bit_rate": "128000"})["quality_rank"], 4)


class FingerprintTests(unittest.TestCase):
    def test_identical_fingerprints_match(self):
        data = np.array([1, 2, 3, 4, 5, 6, 7, 8] * 100, dtype="<u4")
        result = compare_fingerprints(data, data)
        self.assertIsNotNone(result)
        self.assertEqual(result["similarity"], 1.0)
        self.assertEqual(result["offset_frames"], 0)

    def test_unrelated_fingerprints_do_not_match(self):
        left = np.full(800, 0xAAAAAAAA, dtype="<u4")
        right = np.full(800, 0x55555555, dtype="<u4")
        result = compare_fingerprints(left, right)
        self.assertIsNone(result)


class MusicBrainzTests(unittest.TestCase):
    def test_selects_exact_recording_and_skips_compilation_release(self):
        recordings = [{
            "id": "rec-1",
            "title": "Song",
            "length": 200000,
            "artist-credit": [{"name": "Artist", "artist": {"id": "artist-1"}}],
            "releases": [
                {"id": "comp-1", "title": "Hits", "date": "2020", "release-group": {"primary-type": "Album", "secondary-types": ["Compilation"]}},
                {"id": "single-1", "title": "Song", "date": "2018", "release-group": {"primary-type": "Single", "secondary-types": []}},
            ],
        }]
        selected = select_musicbrainz_candidate(recordings, "Song", "Artist", 200.5)
        self.assertEqual(selected["recording"]["id"], "rec-1")
        self.assertEqual(selected["release"]["id"], "single-1")

    def test_accepts_version_qualifier_when_album_matches(self):
        recordings = [{
            "id": "rec-choir",
            "title": "Song (Choir version)",
            "length": 200000,
            "artist-credit": [{"name": "Choir", "artist": {"id": "artist-1"}}],
            "releases": [{
                "id": "rel-choir",
                "title": "Game Soundtrack (Original Game Soundtrack)",
                "date": "2018-03-27",
                "release-group": {"primary-type": "Album", "secondary-types": ["Soundtrack"]},
            }],
        }]
        selected = select_musicbrainz_candidate(recordings, "Song", "Choir", 200.0, album="Game Soundtrack")
        self.assertIsNotNone(selected)
        self.assertEqual(selected["recording"]["id"], "rec-choir")
        self.assertEqual(selected["release"]["id"], "rel-choir")

    def test_rejects_qualifier_when_album_does_not_match(self):
        recordings = [{
            "id": "rec-choir",
            "title": "Song (Choir version)",
            "length": 200000,
            "artist-credit": [{"name": "Choir", "artist": {"id": "artist-1"}}],
            "releases": [{
                "id": "rel-choir",
                "title": "Some Other Album",
                "date": "2018",
                "release-group": {"primary-type": "Album", "secondary-types": []},
            }],
        }]
        self.assertIsNone(select_musicbrainz_candidate(recordings, "Song", "Choir", 200.0, album="Game Soundtrack"))

    def test_rejects_wrong_artist_or_version(self):
        recordings = [{
            "id": "rec-1",
            "title": "Song (Live)",
            "length": 200000,
            "artist-credit": [{"name": "Other Artist", "artist": {"id": "artist-1"}}],
            "releases": [],
        }]
        self.assertIsNone(select_musicbrainz_candidate(recordings, "Song", "Artist", 200.0))


class CatalogDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = CatalogDB(Path(self.tmp.name) / "catalog.sqlite3")

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_import_creates_work_recording_artist_file_and_upgrade(self):
        meta = {
            "title": "Song", "base_title": "Song", "artist_display": "Artist A, Artist B",
            "albumartist": "Artist A", "album": "Record", "release_date": "2020",
            "release_type": "Album", "compilation": False, "mb_recording_id": "rec-1",
            "mb_release_id": "rel-1", "isrc": "ISRC1", "track": 1, "disc": 1,
            "artists": [
                {"name": "Artist A", "role": "primary", "musicbrainz_id": "a-1"},
                {"name": "Artist B", "role": "featured", "musicbrainz_id": "b-1"},
            ],
        }
        version = classify_version("Song")
        file_info = {
            "path": "Artist A/Record/01 Song.mp3", "source_path": "inbox/Song.mp3",
            "sha256": "abc", "fingerprint": b"1234", "codec": "mp3", "bitrate": 320000,
            "sample_rate": 44100, "bit_depth": None, "duration": 200.0,
            "quality_rank": 3, "lossless": False, "quality_label": "lossy_320",
            "source_type": "test", "source_url": "https://example.invalid/song",
        }
        ids = self.db.record_import(meta, version, file_info, confidence="test")
        self.assertGreater(ids["file_id"], 0)
        counts = self.db.counts()
        self.assertEqual(counts["artists"], 2)
        self.assertEqual(counts["works"], 1)
        self.assertEqual(counts["recordings"], 1)
        self.assertEqual(counts["files"], 1)
        self.assertEqual(self.db.find_exact_duplicate("abc")["id"], ids["file_id"])
        self.assertEqual(len(self.db.active_fingerprints()), 1)
        self.assertEqual(counts["quality_upgrades"], 1)

    def test_manual_override_roundtrip(self):
        review_id = self.db.add_review("x.mp3", "quarantine/x.mp3", "abc", "Title", "Artist", None, "metadata_review", {})
        self.db.save_override("abc", review_id, {"artist": "Approved Artist", "title": "Approved Title"})
        override = self.db.get_override("abc")
        self.assertEqual(override["metadata"]["artist"], "Approved Artist")
        self.assertEqual(override["review_id"], review_id)
        self.db.mark_override_applied("abc", 42)
        applied = self.db.get_override("abc")
        self.assertEqual(applied["applied_file_id"], 42)
        self.db.set_review_status(review_id, "resolved", "imported")
        row = self.db.conn.execute("select status, resolved_at, resolution_note from review_queue where id=?", (review_id,)).fetchone()
        self.assertEqual(row["status"], "resolved")
        self.assertIsNotNone(row["resolved_at"])

    def test_review_and_history(self):
        review_id = self.db.add_review("x.mp3", "quarantine/x.mp3", "abc", "Title", "Artist", None, "ambiguous", {"n": 2})
        self.db.add_history("x.mp3", "quarantine/x.mp3", "abc", "review", review_id=review_id, note="ambiguous")
        row = self.db.conn.execute("select status from review_queue where id=?", (review_id,)).fetchone()
        self.assertEqual(row["status"], "pending")
        self.assertEqual(self.db.conn.execute("select count(*) from import_history").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
