import tempfile
import unittest
from pathlib import Path

import numpy as np
from catalog_core import CatalogDB, classify_version, make_version_key
from duplicate_service import (
    DuplicateConfig,
    evaluate_duplicate,
    exact_duplicate_result,
    record_duplicate_result,
)
from duplicate_store import list_duplicate_checks


def incoming_for(title="Song", sha256="incoming-sha", version_key=None, duration=200.0):
    version = classify_version(title)
    return {
        "title": title,
        "artist": "Artist",
        "album": "Album",
        "base_title": version["base_title"],
        "version_type": version["version_type"],
        "version_flags": sorted(version["flags"]),
        "version_key": version_key or make_version_key("Artist", version),
        "duration": duration,
        "sha256": sha256,
        "source_path": "inbox/song.flac",
    }


class DuplicatePolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = CatalogDB(Path(self.tmp.name) / "catalog.sqlite3")
        self.addCleanup(self.db.close)
        self.base = np.zeros(800, dtype=np.uint32)

    def seed_file(self, title="Song", fingerprint=None, sha256="existing-sha"):
        meta = {
            "title": title,
            "artist_display": "Artist",
            "artists": [{"name": "Artist", "role": "primary", "musicbrainz_id": None}],
            "album": "Album",
            "albumartist": "Artist",
            "release_date": "2020",
            "release_type": "Album",
            "compilation": False,
            "mb_recording_id": None,
            "mb_release_id": None,
            "mb_releasegroupid": None,
            "isrc": None,
            "track": 1,
            "disc": 1,
        }
        version = classify_version(title)
        file_info = {
            "path": f"Artist/Album/{title}.flac",
            "source_path": f"Artist/Album/{title}.flac",
            "sha256": sha256,
            "fingerprint": (fingerprint if fingerprint is not None else self.base).tobytes(),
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

    def evaluate(self, incoming, fingerprint=None, config=None):
        return evaluate_duplicate(
            self.db,
            fingerprint_array=self.base if fingerprint is None else fingerprint,
            version_key=incoming["version_key"],
            title=incoming["title"],
            incoming=incoming,
            config=config,
            checked_at="2026-01-02T03:04:05+00:00",
        )

    def test_same_version_high_similarity_is_duplicate_acoustic(self):
        existing = self.seed_file("Song")
        incoming = incoming_for("Song")

        result = self.evaluate(incoming)

        self.assertEqual(result["decision"], "duplicate_acoustic")
        self.assertEqual(result["reason"], "same_version_duplicate")
        self.assertTrue(result["same_version"])
        self.assertEqual(result["checked_at"], "2026-01-02T03:04:05+00:00")
        self.assertEqual(result["matched_file"]["file_id"], existing["file_id"])
        self.assertEqual(result["matched_file"]["recording_id"], existing["recording_id"])
        self.assertEqual(result["similarity"], 1.0)
        self.assertEqual(result["coverage"], 1.0)
        self.assertEqual(result["offset_frames"], 0)
        self.assertIn("thresholds", result)

    def test_different_version_high_similarity_is_review_similar_version(self):
        existing = self.seed_file("Song")
        incoming = incoming_for("Song (Live)")

        result = self.evaluate(incoming)

        self.assertEqual(result["decision"], "review_similar_version")
        self.assertEqual(result["reason"], "similar_different_version")
        self.assertFalse(result["same_version"])
        self.assertEqual(result["matched_file"]["file_id"], existing["file_id"])
        self.assertEqual(result["matched_file"]["version_key"], "song|artist|original|")
        self.assertEqual(result["incoming"]["version_key"], "song|artist|live|live")
        self.assertEqual(result["similarity"], 1.0)
        self.assertEqual(result["coverage"], 1.0)
        self.assertEqual(result["offset_frames"], 0)

    def test_medium_similarity_same_title_is_review_possible_duplicate(self):
        self.seed_file("Song")
        altered = self.base.copy()
        altered[::2] = 0x000000FF
        incoming = incoming_for("Song")

        result = self.evaluate(incoming, fingerprint=altered)

        self.assertEqual(result["decision"], "review_possible_duplicate")
        self.assertEqual(result["reason"], "possible_duplicate")
        self.assertGreater(result["similarity"], 0.85)
        self.assertLess(result["similarity"], 0.90)
        self.assertGreater(result["coverage"], 0.80)
        self.assertIsNotNone(result["offset_frames"])

    def test_threshold_configuration_can_suppress_or_accept_matches(self):
        self.seed_file("Song")
        altered = self.base.copy()
        altered[::2] = 0x000000FF
        incoming = incoming_for("Song")

        strict = DuplicateConfig(similar_audio_similarity=0.95)
        result = self.evaluate(incoming, fingerprint=altered, config=strict)
        self.assertEqual(result["decision"], "no_match")
        self.assertIsNone(result["matched_file"])
        self.assertIsNone(result["similarity"])

    def test_exact_duplicate_result_contains_matched_file_and_sha(self):
        existing = self.seed_file("Song", sha256="same-sha")
        incoming = incoming_for("Song", sha256="same-sha")

        result = exact_duplicate_result(
            self.db,
            sha256="same-sha",
            incoming=incoming,
            checked_at="2026-01-02T03:04:05+00:00",
        )

        self.assertEqual(result["decision"], "duplicate_exact")
        self.assertEqual(result["reason"], "same_sha256")
        self.assertEqual(result["matched_file"]["file_id"], existing["file_id"])
        self.assertEqual(result["matched_file"]["sha256"], "same-sha")
        self.assertIsNone(result["similarity"])
        self.assertIsNone(result["coverage"])
        self.assertIsNone(result["offset_frames"])
        self.assertIsNone(exact_duplicate_result(self.db, sha256="missing", incoming=incoming))

    def test_record_duplicate_result_persists_full_fields(self):
        existing = self.seed_file("Song")
        incoming = incoming_for("Song (Live)")
        result = self.evaluate(incoming)

        check_id = record_duplicate_result(self.db, result, source="import")

        self.assertEqual(result["check_id"], check_id)
        rows = list_duplicate_checks(self.db, incoming_sha256=incoming["sha256"])
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["decision"], "review_similar_version")
        self.assertEqual(row["matched_file_id"], existing["file_id"])
        self.assertEqual(row["matched_recording_id"], existing["recording_id"])
        self.assertEqual(row["incoming_version_key"], "song|artist|live|live")
        self.assertEqual(row["similarity"], 1.0)
        self.assertEqual(row["coverage"], 1.0)
        self.assertEqual(row["offset_frames"], 0)
        self.assertEqual(row["same_version"], 0)
        self.assertEqual(row["details"]["check_id"], check_id)


if __name__ == "__main__":
    unittest.main()
