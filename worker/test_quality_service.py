import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import watch_inbox
from catalog_core import CatalogDB, classify_version
from quality_service import (
    QUALITY_RANK_TITLES,
    QualityError,
    apply_quality_upgrade,
    ensure_lossy_candidate,
    list_quality_upgrades,
    quality_passport,
    scan_quality_upgrades,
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


class QualityQueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = CatalogDB(Path(self.tmp.name) / "catalog.sqlite3")
        self.addCleanup(self.db.close)

    def record_file(self, *, title="Song", codec="mp3", bitrate=320000, bit_depth=None,
                    rank=3, lossless=False, source_url=None, source_type=None, sha256="sha-one",
                    mb_recording_id=None):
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
        file_info = {
            "path": f"Artist/Album/{title}-{sha256}.{codec}",
            "source_path": f"inbox/{title}.{codec}",
            "sha256": sha256,
            "fingerprint": b"\x01\x00\x00\x00" * 100,
            "codec": codec,
            "bitrate": bitrate,
            "sample_rate": 44100,
            "bit_depth": bit_depth,
            "duration": 200.0,
            "quality_rank": rank,
            "lossless": lossless,
            "quality_label": {1: "lossless_24", 2: "lossless_16_or_unknown", 3: "lossy_320", 4: "lossy_lower"}[rank],
            "source_type": source_type,
            "source_url": source_url,
        }
        return self.db.record_import(meta, classify_version(title), file_info, confidence="test")

    def test_lossy_import_creates_candidate_and_links_known_source(self):
        ids = self.record_file(source_url="https://example.invalid/song", source_type="yandex")

        upgrade = self.db.conn.execute("SELECT * FROM quality_upgrades").fetchone()
        self.assertIsNotNone(upgrade)
        self.assertEqual(upgrade["recording_id"], ids["recording_id"])
        self.assertEqual(upgrade["current_file_id"], ids["file_id"])
        self.assertEqual(upgrade["desired_rank"], 2)
        self.assertEqual(upgrade["status"], "pending")
        self.assertEqual(upgrade["revision"], 1)
        self.assertEqual(ids["quality_upgrade_id"], upgrade["id"])
        source = self.db.conn.execute("SELECT * FROM sources WHERE file_id=?", (ids["file_id"],)).fetchone()
        self.assertEqual(source["url"], "https://example.invalid/song")
        self.assertEqual(source["kind"], "yandex")
        self.assertEqual(source["quality_upgrade_id"], upgrade["id"])
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0], 1)

    def test_record_import_rejects_inflated_metadata_for_lossless_and_lossy(self):
        for kwargs in (
            dict(codec="flac", bitrate=None, bit_depth=16, rank=1, lossless=True, sha256="bad-flac"),
            dict(codec="mp3", bitrate=320000, bit_depth=None, rank=1, lossless=True, sha256="bad-mp3"),
        ):
            with self.assertRaises(QualityError):
                self.record_file(**kwargs)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 0)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM recordings").fetchone()[0], 0)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM works").fetchone()[0], 0)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM artists").fetchone()[0], 0)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM quality_upgrades").fetchone()[0], 0)

    def test_lossless_import_creates_no_upgrade_candidate(self):
        ids = self.record_file(
            codec="flac", bitrate=None, bit_depth=16, rank=2, lossless=True,
            source_url="https://example.invalid/flac", source_type="local", sha256="sha-lossless",
        )
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM quality_upgrades").fetchone()[0], 0)
        self.assertIsNone(ids.get("quality_upgrade_id"))
        source = self.db.conn.execute("SELECT * FROM sources WHERE file_id=?", (ids["file_id"],)).fetchone()
        self.assertIsNone(source["quality_upgrade_id"])

    def test_scan_creates_missing_candidates_and_links_existing_sources_idempotently(self):
        ids = self.record_file(source_url="https://example.invalid/old", source_type="yandex", sha256="sha-old")
        upgrade = self.db.conn.execute("SELECT id FROM quality_upgrades").fetchone()
        self.db.conn.execute("DELETE FROM quality_upgrades WHERE id=?", (upgrade["id"],))
        self.db.conn.execute("UPDATE sources SET quality_upgrade_id=NULL WHERE file_id=?", (ids["file_id"],))
        self.db.conn.commit()
        lossless = self.record_file(
            title="Lossless Song", codec="flac", bitrate=None, bit_depth=24, rank=1,
            lossless=True, sha256="sha-lossless", mb_recording_id="mb-lossless",
        )

        first = scan_quality_upgrades(self.db)
        self.assertEqual(first["created"], 1)
        self.assertEqual(first["existing"], 0)
        self.assertEqual(first["linked_sources"], 1)
        upgrade = self.db.conn.execute("SELECT * FROM quality_upgrades WHERE current_file_id=?", (ids["file_id"],)).fetchone()
        self.assertEqual(upgrade["status"], "pending")
        source = self.db.conn.execute("SELECT quality_upgrade_id FROM sources WHERE file_id=?", (ids["file_id"],)).fetchone()
        self.assertEqual(source[0], upgrade["id"])
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM quality_upgrades WHERE current_file_id=?", (lossless["file_id"],)).fetchone()[0], 0)

        second = scan_quality_upgrades(self.db)
        self.assertEqual(second["created"], 0)
        self.assertEqual(second["existing"], 1)
        self.assertEqual(second["linked_sources"], 0)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM quality_upgrades").fetchone()[0], 1)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM sources WHERE file_id=?", (ids["file_id"],)).fetchone()[0], 1)

    def test_list_quality_upgrades_includes_recording_passport_and_source(self):
        ids = self.record_file(source_url="https://example.invalid/song", source_type="yandex")

        upgrades = list_quality_upgrades(self.db)

        self.assertEqual(len(upgrades), 1)
        item = upgrades[0]
        self.assertEqual(item["upgrade_id"], ids["quality_upgrade_id"])
        self.assertEqual(item["recording_id"], ids["recording_id"])
        self.assertEqual(item["title"], "Song")
        self.assertEqual(item["version_type"], "original")
        self.assertEqual(item["quality_rank"], 3)
        self.assertEqual(item["status"], "pending")
        self.assertEqual(item["source_url"], "https://example.invalid/song")
        self.assertEqual(item["source_type"], "yandex")
        self.assertEqual(item["passport"]["file_id"], ids["file_id"])
        self.assertEqual(item["passport"]["quality_rank"], 3)
        self.assertFalse(item["passport"]["lossless"])
        json.dumps(upgrades)

    def test_scan_quality_cli_creates_candidates_with_worker_lock(self):
        ids = self.record_file(source_url="https://example.invalid/song", source_type="yandex")
        self.db.conn.execute("DELETE FROM quality_upgrades WHERE current_file_id=?", (ids["file_id"],))
        self.db.conn.execute("UPDATE sources SET quality_upgrade_id=NULL WHERE file_id=?", (ids["file_id"],))
        self.db.conn.commit()
        root = Path(self.tmp.name)
        for name, value in (
            ("INBOX", root / "inbox"),
            ("LIBRARY", root / "library"),
            ("QUARANTINE", root / "quarantine"),
            ("DATABASE_DIR", root / "database"),
            ("CONFIG_DIR", root / "config"),
        ):
            value.mkdir(parents=True, exist_ok=True)
            patcher = mock.patch.object(watch_inbox, name, new=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        database_path = root / "database" / "catalog.sqlite3"
        target = CatalogDB(database_path)
        target.close()
        connection = sqlite3.connect(database_path)
        try:
            self.db.conn.backup(connection)
        finally:
            connection.close()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            exit_code = watch_inbox.main(["--scan-quality"])
        self.assertEqual(exit_code, 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["created"], 1)
        self.assertEqual(result["linked_sources"], 1)

    def test_ensure_lossy_candidate_rejects_inconsistent_quality_metadata(self):
        ids = self.record_file(sha256="sha-bad")
        self.db.conn.execute(
            "UPDATE files SET quality_rank=1, lossless=0 WHERE id=?",
            (ids["file_id"],),
        )
        self.db.conn.commit()
        with self.assertRaises(QualityError):
            ensure_lossy_candidate(self.db, ids["file_id"])

    def _prepare_replacement(self, *, candidate_rank=1, candidate_codec="flac",
                             candidate_bitrate=None, candidate_bit_depth=24,
                             candidate_lossless=True, candidate_recording_id=None):
        original = self.record_file(
            title="Song", codec="mp3", bitrate=320000, rank=3, lossless=False,
            source_url="https://example.invalid/original", source_type="yandex",
            sha256="sha-old", mb_recording_id="mb-song",
        )
        candidate = self.record_file(
            title="Song", codec=candidate_codec, bitrate=candidate_bitrate,
            bit_depth=candidate_bit_depth, rank=candidate_rank,
            lossless=candidate_lossless, sha256="sha-new", mb_recording_id="mb-song",
        )
        upgrade_id = original["quality_upgrade_id"]
        candidate_id = candidate["file_id"]
        if candidate_recording_id is not None:
            self.db.conn.execute("UPDATE files SET recording_id=? WHERE id=?", (candidate_recording_id, candidate_id))
        self.db.conn.execute("UPDATE files SET status='pending_replacement' WHERE id=?", (candidate_id,))
        self.db.conn.execute(
            "UPDATE quality_upgrades SET candidate_file_id=?, status='candidate_ready', note=? WHERE id=?",
            (candidate_id, "candidate staged", upgrade_id),
        )
        self.db.conn.commit()
        return original, candidate, upgrade_id, candidate_id

    def test_apply_upgrade_retains_old_file_and_preserves_recording_version_history(self):
        original, candidate, upgrade_id, candidate_id = self._prepare_replacement()
        recording_before = dict(self.db.conn.execute("SELECT * FROM recordings WHERE id=?", (original["recording_id"],)).fetchone())
        self.db.add_history("inbox/old.mp3", None, "sha-old", "imported", recording_id=original["recording_id"], file_id=original["file_id"], note="old history")

        result = apply_quality_upgrade(self.db, upgrade_id, candidate_id)

        self.assertEqual(result["outcome"], "quality_upgrade_applied")
        self.assertEqual(result["old_status"], "replaced")
        old_file = dict(self.db.conn.execute("SELECT * FROM files WHERE id=?", (original["file_id"],)).fetchone())
        new_file = dict(self.db.conn.execute("SELECT * FROM files WHERE id=?", (candidate_id,)).fetchone())
        upgrade = dict(self.db.conn.execute("SELECT * FROM quality_upgrades WHERE id=?", (upgrade_id,)).fetchone())
        recording_after = dict(self.db.conn.execute("SELECT * FROM recordings WHERE id=?", (original["recording_id"],)).fetchone())
        self.assertEqual(old_file["status"], "replaced")
        self.assertEqual(old_file["replaced_by_file_id"], candidate_id)
        self.assertEqual(old_file["revision"], 2)
        self.assertEqual(new_file["status"], "active")
        self.assertEqual(new_file["revision"], 2)
        self.assertEqual(upgrade["status"], "applied")
        self.assertEqual(upgrade["candidate_file_id"], candidate_id)
        self.assertEqual(upgrade["revision"], 2)
        self.assertEqual(recording_after, recording_before)
        self.assertEqual(old_file["codec"], "mp3")
        self.assertEqual(old_file["quality_rank"], 3)
        self.assertEqual(new_file["codec"], "flac")
        self.assertEqual(new_file["bit_depth"], 24)
        self.assertEqual(new_file["quality_rank"], 1)
        history = self.db.conn.execute("SELECT * FROM import_history ORDER BY id").fetchall()
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0]["outcome"], "imported")
        audit = history[1]
        self.assertEqual(audit["outcome"], "quality_upgrade_applied")
        self.assertEqual(audit["recording_id"], original["recording_id"])
        self.assertEqual(audit["file_id"], candidate_id)
        note = json.loads(audit["note"])
        self.assertEqual(note["upgrade_id"], upgrade_id)
        self.assertEqual(note["old_file_id"], original["file_id"])
        self.assertEqual(note["new_file_id"], candidate_id)
        self.assertEqual(note["recording_id"], original["recording_id"])
        self.assertEqual(note["version_key"], recording_before["version_key"])
        self.assertEqual(note["old_quality_rank"], 3)
        self.assertEqual(note["new_quality_rank"], 1)
        self.assertFalse(note["delete_old_copy"])
        self.assertEqual(note["old_status"], "replaced")

    def test_apply_upgrade_delete_old_copy_requires_explicit_confirmation(self):
        original, candidate, upgrade_id, candidate_id = self._prepare_replacement()
        with self.assertRaises(QualityError):
            apply_quality_upgrade(self.db, upgrade_id, candidate_id, delete_old_copy=True)
        old_file = self.db.conn.execute("SELECT status, revision FROM files WHERE id=?", (original["file_id"],)).fetchone()
        new_file = self.db.conn.execute("SELECT status FROM files WHERE id=?", (candidate_id,)).fetchone()
        upgrade = self.db.conn.execute("SELECT status, revision FROM quality_upgrades WHERE id=?", (upgrade_id,)).fetchone()
        self.assertEqual((old_file["status"], old_file["revision"]), ("active", 1))
        self.assertEqual(new_file["status"], "pending_replacement")
        self.assertEqual((upgrade["status"], upgrade["revision"]), ("candidate_ready", 1))
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM import_history").fetchone()[0], 0)

        result = apply_quality_upgrade(
            self.db,
            upgrade_id,
            candidate_id,
            delete_old_copy=True,
            confirm_delete_old_copy=True,
        )
        self.assertEqual(result["old_status"], "purged")
        old_file = self.db.conn.execute("SELECT status, replaced_by_file_id FROM files WHERE id=?", (original["file_id"],)).fetchone()
        self.assertEqual((old_file["status"], old_file["replaced_by_file_id"]), ("purged", candidate_id))
        note = json.loads(self.db.conn.execute("SELECT note FROM import_history").fetchone()["note"])
        self.assertTrue(note["delete_old_copy"])
        self.assertEqual(note["old_status"], "purged")

    def test_apply_upgrade_rejects_wrong_recording_or_version_candidate(self):
        original = self.record_file(title="Song", codec="mp3", bitrate=320000, rank=3, lossless=False, sha256="sha-old", mb_recording_id="mb-song")
        other = self.record_file(title="Other Song", codec="flac", bitrate=None, bit_depth=24, rank=1, lossless=True, sha256="sha-other", mb_recording_id="mb-other")
        self.db.conn.execute("UPDATE files SET status='pending_replacement' WHERE id=?", (other["file_id"],))
        self.db.conn.execute("UPDATE quality_upgrades SET candidate_file_id=?, status='candidate_ready' WHERE id=?", (other["file_id"], original["quality_upgrade_id"]))
        self.db.conn.commit()
        with self.assertRaisesRegex(QualityError, "recording"):
            apply_quality_upgrade(self.db, original["quality_upgrade_id"], other["file_id"])
        self.assertEqual(self.db.conn.execute("SELECT status FROM files WHERE id=?", (original["file_id"],)).fetchone()[0], "active")
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM import_history").fetchone()[0], 0)

    def test_apply_upgrade_rejects_worse_rank_wrong_status_and_inflated_metadata(self):
        original, candidate, upgrade_id, candidate_id = self._prepare_replacement(
            candidate_rank=4, candidate_codec="mp3", candidate_bitrate=128000,
            candidate_bit_depth=None, candidate_lossless=False,
        )
        with self.assertRaisesRegex(QualityError, "better"):
            apply_quality_upgrade(self.db, upgrade_id, candidate_id)
        self.db.conn.execute("UPDATE files SET status='active' WHERE id=?", (candidate_id,))
        self.db.conn.commit()
        with self.assertRaisesRegex(QualityError, "pending_replacement"):
            apply_quality_upgrade(self.db, upgrade_id, candidate_id)
        self.db.conn.execute(
            "UPDATE files SET status='pending_replacement', quality_rank=1, lossless=0 WHERE id=?",
            (candidate_id,),
        )
        self.db.conn.commit()
        with self.assertRaises(QualityError):
            apply_quality_upgrade(self.db, upgrade_id, candidate_id)
        self.assertEqual(self.db.conn.execute("SELECT status FROM files WHERE id=?", (original["file_id"],)).fetchone()[0], "active")
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM import_history").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
