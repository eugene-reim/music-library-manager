import unittest

from quality_service import (
    QUALITY_RANK_TITLES,
    QualityError,
    quality_passport,
    validate_quality_fields,
)


def file_row(**overrides):
    row = {
        "id": 1,
        "recording_id": 10,
        "path": "Artist/Album/01 Song.mp3",
        "source_path": "inbox/Song.mp3",
        "sha256": "sha-1",
        "fingerprint_algorithm": 2,
        "codec": "mp3",
        "bitrate": 320000,
        "sample_rate": 44100,
        "bit_depth": None,
        "duration": 200.0,
        "quality_rank": 3,
        "lossless": 0,
        "quality_label": "lossy_320",
        "status": "active",
        "source_type": "yandex",
        "source_url": "https://example.invalid/song",
        "imported_at": "2026-01-01T00:00:00+00:00",
        "revision": 1,
    }
    row.update(overrides)
    return row


class QualityRankValidationTests(unittest.TestCase):
    def test_rank_titles_cover_required_quality_levels(self):
        self.assertEqual(QUALITY_RANK_TITLES[1], "24-bit Lossless")
        self.assertEqual(QUALITY_RANK_TITLES[2], "16-bit Lossless")
        self.assertIn("320", QUALITY_RANK_TITLES[3])
        self.assertIn("Lossy", QUALITY_RANK_TITLES[4])

    def test_valid_quality_levels_are_accepted(self):
        for row in (
            file_row(codec="flac", bitrate=None, bit_depth=24, quality_rank=1, lossless=1, quality_label="lossless_24"),
            file_row(codec="flac", bitrate=None, bit_depth=16, quality_rank=2, lossless=1, quality_label="lossless_16_or_unknown"),
            file_row(codec="flac", bitrate=None, bit_depth=None, quality_rank=2, lossless=1, quality_label="lossless_16_or_unknown"),
            file_row(),
            file_row(bitrate=128000, quality_rank=4, quality_label="lossy_lower"),
            file_row(bitrate=None, quality_rank=4, quality_label="lossy_lower"),
        ):
            self.assertIs(validate_quality_fields(row), True)

    def test_inconsistent_or_inflated_quality_metadata_is_rejected(self):
        bad_rows = (
            file_row(quality_rank=0),
            file_row(quality_rank=5),
            file_row(codec="mp3", bitrate=128000, quality_rank=1, lossless=0),
            file_row(codec="flac", bitrate=None, bit_depth=16, quality_rank=1, lossless=1),
            file_row(codec="flac", bitrate=None, bit_depth=16, quality_rank=2, lossless=0),
            file_row(codec="mp3", bitrate=320000, quality_rank=3, lossless=1),
            file_row(codec="mp3", bitrate=128000, quality_rank=3, lossless=0),
            file_row(codec="mp3", bitrate=320000, quality_rank=4, lossless=0),
            file_row(codec="flac", bitrate=None, bit_depth=16, quality_rank=2, lossless=0),
            file_row(codec="mp3", bitrate=320000, quality_rank=3, lossless=0, sample_rate=0),
            file_row(codec="mp3", bitrate=320000, quality_rank=3, lossless=0, duration=0),
        )
        for row in bad_rows:
            with self.assertRaises(QualityError, msg=str(row)):
                validate_quality_fields(row)

    def test_quality_passport_copies_measured_fields_without_mutation(self):
        row = file_row()
        before = dict(row)
        passport = quality_passport(row)
        self.assertEqual(row, before)
        self.assertEqual(passport["file_id"], 1)
        self.assertEqual(passport["quality_rank"], 3)
        self.assertEqual(passport["rank_title"], QUALITY_RANK_TITLES[3])
        self.assertIs(passport["lossless"], False)
        self.assertEqual(passport["codec"], "mp3")
        self.assertEqual(passport["bitrate"], 320000)
        self.assertEqual(passport["sha256"], "sha-1")
        self.assertEqual(passport["source_url"], "https://example.invalid/song")
        self.assertEqual(passport["revision"], 1)

    def test_lossless_passport_reports_boolean_lossless(self):
        row = file_row(codec="flac", bitrate=None, bit_depth=24, quality_rank=1, lossless=1, quality_label="lossless_24")
        passport = quality_passport(row)
        self.assertIs(passport["lossless"], True)
        self.assertEqual(passport["rank_title"], "24-bit Lossless")


if __name__ == "__main__":
    unittest.main()
