import tempfile
import unittest
from pathlib import Path

import numpy as np
from catalog_core import CatalogDB, classify_version, make_version_key
from duplicate_service import (
    DuplicateConfig,
    evaluate_duplicate,
    exact_duplicate_result,
    recompute_duplicates,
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

    def seed_file(self, title="Song", fingerprint=None, sha256="existing-sha", mb_recording_id=None):
        meta = {
            "title": title,
            "artist_display": "Artist",
            "artists": [{"name": "Artist", "role": "primary", "musicbrainz_id": None}],
            "album": "Album",
            "albumartist": "Artist",
            "release_date": "2020",
            "release_type": "Album",
            "compilation": False,
            "mb_recording_id": mb_recording_id,
            "mb_release_id": None,
            "mb_releasegroupid": None,
            "isrc": None,
            "track": 1,
            "disc": 1,
        }
        version = classify_version(title)
        file_info = {
            "path": f"Artist/Album/{title}-{sha256}.flac",
            "source_path": f"Artist/Album/{title}-{sha256}.flac",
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

    def test_recompute_finds_existing_different_version_duplicates_without_moving_files(self):
        first = self.seed_file("Song", sha256="sha-one", mb_recording_id="mb-1")
        second = self.seed_file("Song (Live)", sha256="sha-two", mb_recording_id="mb-2")

        results = recompute_duplicates(
            self.db,
            config=DuplicateConfig(),
            checked_at="2026-01-02T03:04:05+00:00",
        )

        self.assertEqual(len(results), 1)
        result = results[0]
        self.assertEqual(result["decision"], "review_similar_version")
        self.assertEqual(result["reason"], "similar_different_version")
        self.assertFalse(result["same_version"])
        self.assertEqual(result["matched_file"]["file_id"], first["file_id"])
        self.assertEqual(result["incoming"]["file_id"], second["file_id"])
        self.assertEqual(result["similarity"], 1.0)
        self.assertEqual(result["coverage"], 1.0)
        self.assertEqual(result["offset_frames"], 0)
        rows = list_duplicate_checks(self.db, source="recompute")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["decision"], "review_similar_version")
        self.assertEqual(rows[0]["matched_file_id"], first["file_id"])
        self.assertEqual(rows[0]["incoming_sha256"], "sha-two")
        self.assertEqual(rows[0]["similarity"], 1.0)
        self.assertEqual(rows[0]["coverage"], 1.0)
        self.assertEqual(rows[0]["offset_frames"], 0)
        statuses = [row["status"] for row in self.db.conn.execute("SELECT status FROM files ORDER BY id")]
        self.assertEqual(statuses, ["active", "active"])
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM review_queue").fetchone()[0], 0)

    def test_recompute_is_idempotent_across_repeated_runs(self):
        first = self.seed_file("Song", sha256="sha-one", mb_recording_id="mb-1")
        second = self.seed_file("Song (Live)", sha256="sha-two", mb_recording_id="mb-2")

        first_run = recompute_duplicates(self.db, checked_at="2026-01-02T03:04:05+00:00")
        second_run = recompute_duplicates(self.db, checked_at="2026-01-02T04:05:06+00:00")

        self.assertEqual(len(first_run), 1)
        self.assertEqual(len(second_run), 1)
        self.assertEqual(first_run[0]["check_id"], second_run[0]["check_id"])
        rows = list_duplicate_checks(self.db, source="recompute")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["checked_at"], "2026-01-02T04:05:06+00:00")
        self.assertEqual(rows[0]["matched_file_id"], first["file_id"])
        self.assertEqual(rows[0]["incoming_sha256"], "sha-two")
        self.assertEqual(rows[0]["details"]["check_id"], rows[0]["id"])
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM files WHERE status='active'").fetchone()[0], 2)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM review_queue").fetchone()[0], 0)
        self.assertTrue(second)

    def test_recompute_finds_same_version_existing_duplicates(self):
        first = self.seed_file("Song", sha256="sha-one", mb_recording_id="mb-1")
        second = self.seed_file("Song", sha256="sha-two", mb_recording_id="mb-2")

        results = recompute_duplicates(self.db, checked_at="2026-01-02T03:04:05+00:00")

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["decision"], "duplicate_acoustic")
        self.assertTrue(results[0]["same_version"])
        self.assertEqual(results[0]["matched_file"]["file_id"], first["file_id"])
        self.assertEqual(results[0]["incoming"]["file_id"], second["file_id"])
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM files WHERE status='active'").fetchone()[0], 2)

    def test_recompute_returns_empty_list_for_unique_fingerprints(self):
        self.seed_file("Song", fingerprint=self.base, sha256="sha-one", mb_recording_id="mb-1")
        other = np.full(800, 0xAAAAAAAA, dtype=np.uint32)
        self.seed_file("Other", fingerprint=other, sha256="sha-two", mb_recording_id="mb-2")

        results = recompute_duplicates(self.db, checked_at="2026-01-02T03:04:05+00:00")

        self.assertEqual(results, [])
        self.assertEqual(list_duplicate_checks(self.db, source="recompute"), [])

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
