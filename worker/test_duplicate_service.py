import tempfile
import unittest
from pathlib import Path

import numpy as np
from catalog_core import CatalogDB
from duplicate_service import DuplicateConfig, compare_fingerprints
from duplicate_store import list_duplicate_checks, record_duplicate_check


class DuplicateConfigTests(unittest.TestCase):
    def test_defaults(self):
        config = DuplicateConfig()
        self.assertEqual(config.max_offset, 160)
        self.assertEqual(config.coarse_step, 4)
        self.assertEqual(config.min_length_ratio, 0.64)
        self.assertEqual(config.coarse_similarity, 0.72)
        self.assertEqual(config.min_overlap_ratio, 0.65)
        self.assertEqual(config.min_overlap_frames, 100)
        self.assertEqual(config.coverage_penalty, 0.075)
        self.assertEqual(config.similar_audio_similarity, 0.80)
        self.assertEqual(config.duplicate_similarity, 0.90)
        self.assertEqual(config.duplicate_coverage, 0.95)

    def test_from_env_overrides_and_validates(self):
        config = DuplicateConfig.from_env({
            "MUSIC_DUPLICATE_MAX_OFFSET": "80",
            "MUSIC_DUPLICATE_COARSE_STEP": "2",
            "MUSIC_DUPLICATE_MIN_LENGTH_RATIO": "0.5",
            "MUSIC_DUPLICATE_COARSE_SIMILARITY": "0.7",
            "MUSIC_DUPLICATE_MIN_OVERLAP_RATIO": "0.6",
            "MUSIC_DUPLICATE_MIN_OVERLAP_FRAMES": "50",
            "MUSIC_DUPLICATE_COVERAGE_PENALTY": "0.05",
            "MUSIC_DUPLICATE_SIMILAR_AUDIO_SIMILARITY": "0.75",
            "MUSIC_DUPLICATE_SIMILARITY": "0.92",
            "MUSIC_DUPLICATE_COVERAGE": "0.96",
        })
        self.assertEqual(config.max_offset, 80)
        self.assertEqual(config.coarse_step, 2)
        self.assertEqual(config.min_length_ratio, 0.5)
        self.assertEqual(config.coarse_similarity, 0.7)
        self.assertEqual(config.min_overlap_ratio, 0.6)
        self.assertEqual(config.min_overlap_frames, 50)
        self.assertEqual(config.coverage_penalty, 0.05)
        self.assertEqual(config.similar_audio_similarity, 0.75)
        self.assertEqual(config.duplicate_similarity, 0.92)
        self.assertEqual(config.duplicate_coverage, 0.96)
        self.assertEqual(DuplicateConfig.from_env({}), DuplicateConfig())

    def test_invalid_environment_values_are_rejected(self):
        for env in (
            {"MUSIC_DUPLICATE_MAX_OFFSET": "0"},
            {"MUSIC_DUPLICATE_COARSE_STEP": "-1"},
            {"MUSIC_DUPLICATE_MIN_LENGTH_RATIO": "1.5"},
            {"MUSIC_DUPLICATE_COARSE_SIMILARITY": "-0.1"},
            {"MUSIC_DUPLICATE_COVERAGE_PENALTY": "-0.1"},
            {"MUSIC_DUPLICATE_SIMILARITY": "not-a-number"},
            {"MUSIC_DUPLICATE_COVERAGE": "2"},
            {"MUSIC_DUPLICATE_MIN_OVERLAP_FRAMES": "0"},
        ):
            with self.assertRaises(ValueError, msg=str(env)):
                DuplicateConfig.from_env(env)


class FingerprintComparisonTests(unittest.TestCase):
    def setUp(self):
        rng = np.random.default_rng(20261219)
        self.base = rng.integers(0, 2**32, size=800, dtype=np.uint32)

    def test_identical_fingerprints_match(self):
        result = compare_fingerprints(self.base, self.base.copy())
        self.assertEqual(set(result), {"score", "similarity", "coverage", "offset_frames", "overlap_frames"})
        self.assertEqual(result["similarity"], 1.0)
        self.assertEqual(result["coverage"], 1.0)
        self.assertEqual(result["offset_frames"], 0)
        self.assertEqual(result["score"], 1.0)

    def test_small_positive_and_negative_offsets_are_found(self):
        delayed = np.concatenate([np.zeros(5, dtype=np.uint32), self.base[:-5]])
        positive = compare_fingerprints(self.base, delayed)
        self.assertIsNotNone(positive)
        self.assertEqual(abs(positive["offset_frames"]), 5)
        self.assertEqual(positive["similarity"], 1.0)
        self.assertGreater(positive["coverage"], 0.98)

        advanced = np.concatenate([self.base[5:], np.zeros(5, dtype=np.uint32)])
        negative = compare_fingerprints(self.base, advanced)
        self.assertIsNotNone(negative)
        self.assertEqual(abs(negative["offset_frames"]), 5)
        self.assertEqual(negative["similarity"], 1.0)

    def test_unrelated_fingerprints_do_not_match(self):
        left = np.full(800, 0xAAAAAAAA, dtype=np.uint32)
        right = np.full(800, 0x55555555, dtype=np.uint32)
        self.assertIsNone(compare_fingerprints(left, right))

    def test_configuration_changes_matching_thresholds(self):
        shifted = np.concatenate([np.zeros(4, dtype=np.uint32), self.base[:-4]])
        self.assertIsNotNone(compare_fingerprints(self.base, shifted))
        narrow = DuplicateConfig(max_offset=2, coarse_step=1)
        self.assertIsNone(compare_fingerprints(self.base, shifted, config=narrow))
        wide = DuplicateConfig(max_offset=8, coarse_step=2)
        result = compare_fingerprints(self.base, shifted, config=wide)
        self.assertIsNotNone(result)
        self.assertEqual(abs(result["offset_frames"]), 4)

    def test_explicit_override_parameters_take_precedence(self):
        shifted = np.concatenate([np.zeros(4, dtype=np.uint32), self.base[:-4]])
        result = compare_fingerprints(self.base, shifted, max_offset=8, coarse_step=2)
        self.assertIsNotNone(result)
        self.assertEqual(abs(result["offset_frames"]), 4)
        self.assertIsNone(compare_fingerprints(self.base, shifted, max_offset=2, coarse_step=1))


class DuplicateStoreTests(unittest.TestCase):
    def test_record_and_list_duplicate_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = CatalogDB(Path(tmp) / "catalog.sqlite3")
            try:
                result = {
                    "checked_at": "2026-01-02T03:04:05+00:00",
                    "decision": "review_similar_version",
                    "reason": "similar_different_version",
                    "incoming": {
                        "sha256": "incoming-sha",
                        "source_path": "inbox/a.flac",
                        "version_key": "song|artist|live|live",
                    },
                    "matched_file": {"file_id": None, "recording_id": None},
                    "similarity": 0.97,
                    "coverage": 0.99,
                    "offset_frames": -4,
                    "overlap_frames": 790,
                    "score": 0.969,
                    "same_version": False,
                }
                check_id = record_duplicate_check(db, result, source="recompute")
                self.assertGreater(check_id, 0)
                rows = list_duplicate_checks(db, incoming_sha256="incoming-sha", source="recompute")
                self.assertEqual(len(rows), 1)
                row = rows[0]
                self.assertEqual(row["decision"], "review_similar_version")
                self.assertEqual(row["reason"], "similar_different_version")
                self.assertEqual(row["similarity"], 0.97)
                self.assertEqual(row["coverage"], 0.99)
                self.assertEqual(row["offset_frames"], -4)
                self.assertEqual(row["overlap_frames"], 790)
                self.assertEqual(row["same_version"], 0)
                self.assertEqual(row["details"], result)
                self.assertEqual(list_duplicate_checks(db, decision="duplicate_exact"), [])
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
