import contextlib
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import watch_inbox
from catalog_core import CatalogDB, classify_version
from job_runtime import RetryableJobError


def make_release(**overrides):
    release = {
        "id": "rel-1",
        "title": "Album",
        "date": "2020-05-01",
        "release-group": {
            "id": "rg-1",
            "primary-type": "Album",
            "secondary-types": [],
        },
        "media": [{
            "position": 1,
            "track": [{"title": "Song", "length": 200000, "number": "1"}],
        }],
    }
    release.update(overrides)
    return release


def make_candidate(recording_id="rec-1", title="Song", **overrides):
    candidate = {
        "id": recording_id,
        "title": title,
        "length": 200000,
        "artist-credit": [{"name": "Artist", "artist": {"id": "artist-1"}}],
        "isrcs": ["ISRC1"],
        "releases": [make_release()],
    }
    candidate.update(overrides)
    return candidate


class WatchInboxMetadataTests(unittest.TestCase):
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
        self._set("INBOX", self.inbox)
        self._set("LIBRARY", self.library)
        self._set("QUARANTINE", self.quarantine)
        self._set("DATABASE_DIR", self.database_dir)
        self.db = CatalogDB(self.database_dir / "catalog.sqlite3")
        self.addCleanup(self.db.close)
        self.path = self.inbox / "Artist - Song.flac"
        self.path.write_bytes(b"audio-bytes")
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

    def _patch(self, name, **kwargs):
        patcher = mock.patch.object(watch_inbox, name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _set(self, name, value):
        patcher = mock.patch.object(watch_inbox, name, new=value)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _process(self):
        with contextlib.redirect_stdout(io.StringIO()):
            watch_inbox.process_file(self.path, self.db)

    def _fake_import(self, target_relative):
        captured = {}

        def fake_import(path, meta, library_root=None, before_move=None):
            captured["meta"] = meta
            target = self.library / target_relative
            target.parent.mkdir(parents=True, exist_ok=True)
            if before_move is not None:
                before_move(Path(path), target, "library", None)
            shutil.move(str(path), str(target))
            return target

        self._patch("import_to_library", side_effect=fake_import)
        return captured

    def test_ambiguous_candidates_go_to_review_with_stored_decision_and_untouched_file(self):
        self._patch("musicbrainz_lookup", return_value=[
            make_candidate(recording_id="rec-1"),
            make_candidate(
                recording_id="rec-2",
                releases=[make_release(id="rel-2")],
            ),
        ])
        self._patch("import_to_library", side_effect=AssertionError("ambiguous file must not import"))

        self._process()

        self.assertFalse(self.path.exists())
        quarantined = self.quarantine / "metadata_review" / self.path.name
        self.assertEqual(quarantined.read_bytes(), b"audio-bytes")
        report = json.loads(quarantined.with_name(quarantined.name + ".reason.json").read_text(encoding="utf-8"))
        self.assertEqual(report["details"]["metadata_decision"]["outcome"], "review_required")
        row = self.db.conn.execute("SELECT * FROM review_queue").fetchone()
        self.assertEqual(row["reason"], "metadata_review")
        self.assertEqual(row["status"], "pending")
        details = json.loads(row["details_json"])
        decision = details["metadata_decision"]
        self.assertEqual(decision["outcome"], "review_required")
        self.assertEqual(decision["confidence"], "manual_review")
        self.assertEqual(decision["reason_code"], "ambiguous_candidates")
        self.assertIsNone(decision["matched"])
        self.assertTrue(decision["decided_at"].endswith("+00:00"))
        self.assertEqual(decision["evidence"]["candidate_count"], 2)
        self.assertEqual(len(decision["evidence"]["candidates"]), 2)
        self.assertEqual(decision["evidence"]["input"]["title"], "Song")
        self.assertEqual(decision["evidence"]["input"]["album"], "Album")
        self.assertIn("version", decision["evidence"]["input"])
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM recordings").fetchone()[0], 0)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 0)
        history = self.db.conn.execute("SELECT outcome FROM import_history ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(history["outcome"], "metadata_review")

    def test_conflicting_version_goes_to_review_with_candidate_reasons(self):
        self.audio["tags"]["title"] = "Song (Live)"
        self._patch("musicbrainz_lookup", return_value=[make_candidate(title="Song")])
        self._patch("import_to_library", side_effect=AssertionError("conflicting file must not import"))

        self._process()

        row = self.db.conn.execute("SELECT details_json FROM review_queue").fetchone()
        decision = json.loads(row["details_json"])["metadata_decision"]
        self.assertEqual(decision["outcome"], "review_required")
        self.assertEqual(decision["reason_code"], "no_matching_candidate")
        self.assertIn("version_mismatch", decision["evidence"]["candidates"][0]["reasons"])
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 0)

    def test_matched_file_imports_with_stored_confidence_decision_and_evidence(self):
        self._patch("musicbrainz_lookup", return_value=[make_candidate()])
        captured = self._fake_import("Artist/2020 - Album/01 Song.flac")

        self._process()

        self.assertFalse(self.path.exists())
        target = self.library / "Artist/2020 - Album/01 Song.flac"
        self.assertTrue(target.is_file())
        self.assertEqual(captured["meta"]["mb_recording_id"], "rec-1")
        self.assertEqual(captured["meta"]["album"], "Album")
        recording = self.db.conn.execute("SELECT * FROM recordings").fetchone()
        self.assertEqual(recording["musicbrainz_id"], "rec-1")
        self.assertEqual(recording["confidence"], "musicbrainz_exact")
        file_row = self.db.conn.execute("SELECT * FROM files").fetchone()
        self.assertEqual(file_row["source_type"], "musicbrainz_exact")
        self.assertEqual(file_row["source_url"], "https://musicbrainz.org/recording/rec-1")
        history = self.db.conn.execute("SELECT * FROM import_history ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(history["outcome"], "imported")
        note = json.loads(history["note"])
        self.assertEqual(note["confidence"], "musicbrainz_exact")
        self.assertEqual(note["mb_recording_id"], "rec-1")
        decision = note["metadata_decision"]
        self.assertEqual(decision["outcome"], "matched")
        self.assertEqual(decision["confidence"], "musicbrainz_exact")
        self.assertEqual(decision["reason_code"], "exact_match")
        self.assertTrue(decision["decided_at"].endswith("+00:00"))
        self.assertEqual(decision["matched"]["recording_id"], "rec-1")
        self.assertEqual(decision["matched"]["release_id"], "rel-1")
        self.assertEqual(decision["matched"]["isrc"], "ISRC1")
        self.assertEqual(decision["matched"]["artist_ids"], ["artist-1"])
        comparisons = decision["evidence"]["comparisons"]
        self.assertEqual(comparisons["title"]["status"], "match")
        self.assertEqual(comparisons["artist"]["status"], "match")
        self.assertEqual(comparisons["album"]["status"], "match")
        self.assertEqual(comparisons["duration"]["status"], "match")
        self.assertEqual(comparisons["version"]["status"], "match")
        self.assertEqual(decision["evidence"]["candidate_count"], 1)

    def test_manual_override_import_stores_manual_decision(self):
        self.audio["tags"]["title"] = "Override Song"
        self.db.save_override(
            self.digest,
            None,
            {
                "artist": "Artist",
                "title": "Override Song",
                "album": "Override Album",
                "albumartist": "Override Album Artist",
                "track": "7",
                "disc": "2",
                "date": "2021",
            },
        )
        self._patch("musicbrainz_lookup", side_effect=AssertionError("manual override must not call MusicBrainz"))
        self._fake_import("Override Album Artist/2021 - Override Album/07 Override Song.flac")

        self._process()

        history = self.db.conn.execute("SELECT * FROM import_history ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(history["outcome"], "imported_manual")
        note = json.loads(history["note"])
        decision = note["metadata_decision"]
        self.assertEqual(decision["outcome"], "matched")
        self.assertEqual(decision["confidence"], "manual_review")
        self.assertEqual(decision["reason_code"], "manual_override")
        self.assertTrue(decision["decided_at"].endswith("+00:00"))
        self.assertEqual(decision["evidence"]["override"]["title"], "Override Song")
        original_input = decision["evidence"]["input"]
        self.assertEqual(original_input["title"], "Override Song")
        self.assertEqual(original_input["album"], "Album")
        self.assertEqual(original_input["albumartist"], "Artist")
        self.assertEqual(original_input["track"], "1/10")
        self.assertEqual(original_input["disc"], "1/1")
        self.assertEqual(original_input["date"], "2020")
        self.assertEqual(decision["evidence"]["override"]["album"], "Override Album")
        self.assertEqual(decision["evidence"]["override"]["albumartist"], "Override Album Artist")
        self.assertEqual(decision["evidence"]["override"]["track"], "7")
        self.assertEqual(decision["evidence"]["override"]["disc"], "2")
        self.assertEqual(decision["evidence"]["override"]["date"], "2021")
        self.assertEqual(self.db.conn.execute("SELECT confidence FROM recordings").fetchone()[0], "manual_review")
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 1)

    def test_manual_override_with_various_artists_imports_as_compilation(self):
        self.audio["tags"]["title"] = "Override Song"
        self.db.save_override(
            self.digest,
            None,
            {
                "artist": "Artist",
                "title": "Override Song",
                "album": "Collection",
                "albumartist": "Various Artists",
                "track": "7",
                "disc": "1",
                "date": "2021",
            },
        )
        self._patch("musicbrainz_lookup", side_effect=AssertionError("manual override must not call MusicBrainz"))
        captured = self._fake_import("Compilations/2021 - Collection/07 Override Song.flac")

        self._process()

        self.assertEqual(captured["meta"]["albumartist"], "Various Artists")
        self.assertEqual(captured["meta"]["compilation"], False)
        file_row = self.db.conn.execute("SELECT path FROM files").fetchone()
        self.assertEqual(file_row["path"], "Compilations/2021 - Collection/07 Override Song.flac")

    def _seed_existing_file(self, sha256):
        meta = {
            "title": "Song",
            "artist_display": "Artist",
            "artists": [{"name": "Artist", "role": "primary", "musicbrainz_id": None}],
            "album": None,
            "albumartist": None,
            "release_date": None,
            "release_type": None,
            "compilation": False,
            "mb_recording_id": None,
            "mb_release_id": None,
            "mb_releasegroupid": None,
            "isrc": None,
            "track": None,
            "disc": None,
        }
        version = classify_version("Song")
        file_info = {
            "path": "Artist/Song.flac",
            "source_path": "Artist/Song.flac",
            "sha256": sha256,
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
        return self.db.record_import(meta, version, file_info, confidence="seeded_library")

    def test_musicbrainz_unavailable_leaves_file_in_inbox_for_retry(self):
        self._patch(
            "musicbrainz_lookup",
            side_effect=watch_inbox.MusicBrainzUnavailable("down", retry_after=45),
        )
        self._patch("import_to_library", side_effect=AssertionError("unavailable match must not import"))
        watch_inbox._seen[str(self.path)] = ((1, 1), 0)
        self.addCleanup(watch_inbox._seen.clear)

        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(RetryableJobError) as ctx:
                watch_inbox.process_file(self.path, self.db)

        self.assertEqual(ctx.exception.code, "upstream_unavailable")
        self.assertEqual(ctx.exception.summary, "MusicBrainz temporarily unavailable.")
        self.assertEqual(ctx.exception.retry_after, 45)
        self.assertTrue(self.path.is_file())
        self.assertIn(str(self.path), watch_inbox._seen)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM review_queue").fetchone()[0], 0)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 0)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM recordings").fetchone()[0], 0)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM import_history").fetchone()[0], 0)

    def test_decode_failure_quarantines_file(self):
        self._patch("validate_audio", side_effect=RuntimeError("decode failed: corrupt"))

        self._process()

        self.assertFalse(self.path.exists())
        quarantined = self.quarantine / "decode_failed" / self.path.name
        self.assertTrue(quarantined.is_file())
        row = self.db.conn.execute("SELECT reason FROM review_queue").fetchone()
        self.assertEqual(row["reason"], "decode_failed")
        history = self.db.conn.execute("SELECT outcome FROM import_history ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(history["outcome"], "decode_failed")
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 0)

    def test_missing_metadata_quarantines_file(self):
        self.path = self.inbox / "Song.flac"
        self.path.write_bytes(b"audio-bytes")
        self.audio["tags"] = {}

        self._process()

        self.assertTrue((self.quarantine / "missing_metadata" / "Song.flac").is_file())
        row = self.db.conn.execute("SELECT reason FROM review_queue").fetchone()
        self.assertEqual(row["reason"], "missing_metadata")
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 0)

    def test_exact_duplicate_quarantines_without_review(self):
        existing = self._seed_existing_file(self.digest)
        self._patch("import_to_library", side_effect=AssertionError("duplicate must not import"))

        self._process()

        quarantined = self.quarantine / "duplicate_exact" / self.path.name
        self.assertTrue(quarantined.is_file())
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM review_queue").fetchone()[0], 0)
        history = self.db.conn.execute("SELECT outcome FROM import_history ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(history["outcome"], "duplicate_exact")
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 1)
        check = self.db.conn.execute("SELECT * FROM duplicate_checks ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(check["decision"], "duplicate_exact")
        self.assertEqual(check["reason"], "same_sha256")
        self.assertEqual(check["source"], "import")
        self.assertEqual(check["matched_file_id"], existing["file_id"])
        self.assertEqual(check["incoming_sha256"], self.digest)
        self.assertIsNone(check["similarity"])
        self.assertIsNone(check["coverage"])
        self.assertIsNone(check["offset_frames"])
        self.assertIn("check_id", json.loads(check["details_json"]))
        report = json.loads(quarantined.with_name(quarantined.name + ".reason.json").read_text(encoding="utf-8"))
        self.assertEqual(report["details"]["duplicate_check"]["decision"], "duplicate_exact")

    def test_acoustic_duplicate_quarantines_without_review(self):
        existing = self._seed_existing_file("b" * 64)
        self._patch("import_to_library", side_effect=AssertionError("duplicate must not import"))

        self._process()

        self.assertTrue((self.quarantine / "duplicate_acoustic" / self.path.name).is_file())
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM review_queue").fetchone()[0], 0)
        history = self.db.conn.execute("SELECT outcome FROM import_history ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(history["outcome"], "duplicate_acoustic")
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 1)
        check = self.db.conn.execute("SELECT * FROM duplicate_checks ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(check["decision"], "duplicate_acoustic")
        self.assertEqual(check["reason"], "same_version_duplicate")
        self.assertEqual(check["source"], "import")
        self.assertEqual(check["matched_file_id"], existing["file_id"])
        self.assertEqual(check["incoming_sha256"], self.digest)
        self.assertEqual(check["similarity"], 1.0)
        self.assertEqual(check["coverage"], 1.0)
        self.assertEqual(check["offset_frames"], 0)
        self.assertEqual(check["same_version"], 1)


if __name__ == "__main__":
    unittest.main()
