import contextlib
import email.utils
import io
import json
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import library_import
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


class MusicBrainzRetryLookupTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(watch_inbox, "MB_ENABLED", True)
        self.addCleanup(patcher.stop)
        patcher.start()
        patcher = mock.patch.object(watch_inbox, "_last_mb_request", 0.0)
        self.addCleanup(patcher.stop)
        patcher.start()
        patcher = mock.patch.object(watch_inbox.time, "sleep")
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def _http_error(self, code, headers=None):
        error = urllib.error.HTTPError(
            "https://musicbrainz.org/ws/2/recording/",
            code,
            "error",
            headers or {},
            None,
        )
        self.addCleanup(error.close)
        return error

    def test_429_raises_with_retry_after_header(self):
        error = self._http_error(429, {"Retry-After": "45"})
        with mock.patch.object(urllib.request, "urlopen", side_effect=error):
            with self.assertRaises(watch_inbox.MusicBrainzUnavailable) as ctx:
                watch_inbox.musicbrainz_lookup("Song", "Artist", 200.0)
        self.assertEqual(ctx.exception.retry_after, 45)
        self.assertIn("429", str(ctx.exception))

    def test_transient_http_codes_without_header_have_no_retry_after(self):
        for code in (500, 502, 503):
            with self.subTest(code=code):
                error = self._http_error(code)
                with mock.patch.object(urllib.request, "urlopen", side_effect=error):
                    with self.assertRaises(watch_inbox.MusicBrainzUnavailable) as ctx:
                        watch_inbox.musicbrainz_lookup("Song", "Artist", 200.0)
                self.assertIsNone(ctx.exception.retry_after)
                self.assertIn(str(code), str(ctx.exception))

    def test_http_date_retry_after_header_is_parsed(self):
        future = datetime.now(timezone.utc) + timedelta(seconds=3600)
        header = email.utils.format_datetime(future, usegmt=True)
        error = self._http_error(503, {"Retry-After": header})
        with mock.patch.object(urllib.request, "urlopen", side_effect=error):
            with self.assertRaises(watch_inbox.MusicBrainzUnavailable) as ctx:
                watch_inbox.musicbrainz_lookup("Song", "Artist", 200.0)
        self.assertIsNotNone(ctx.exception.retry_after)
        self.assertGreaterEqual(ctx.exception.retry_after, 3590)
        self.assertLessEqual(ctx.exception.retry_after, 3600)

    def test_invalid_or_past_retry_after_header_is_ignored(self):
        past = datetime.now(timezone.utc) - timedelta(seconds=60)
        header = email.utils.format_datetime(past, usegmt=True)
        for value in ("not-a-date", "0", header):
            with self.subTest(value=value):
                error = self._http_error(429, {"Retry-After": value})
                with mock.patch.object(urllib.request, "urlopen", side_effect=error):
                    with self.assertRaises(watch_inbox.MusicBrainzUnavailable) as ctx:
                        watch_inbox.musicbrainz_lookup("Song", "Artist", 200.0)
                self.assertIsNone(ctx.exception.retry_after)

    def test_timeout_and_network_errors_raise_retryable_unavailable_with_safe_message(self):
        for error in (TimeoutError("timed out"), urllib.error.URLError("network down"), OSError("socket failed")):
            with self.subTest(error=type(error).__name__):
                with mock.patch.object(urllib.request, "urlopen", side_effect=error):
                    with self.assertRaises(watch_inbox.MusicBrainzUnavailable) as ctx:
                        watch_inbox.musicbrainz_lookup("Song", "Artist", 200.0)
                self.assertIsNone(ctx.exception.retry_after)
                message = str(ctx.exception)
                self.assertTrue(message)
                self.assertNotIn("network down", message)
                self.assertNotIn("socket failed", message)
                self.assertNotIn("/", message)

    def test_400_returns_empty_list(self):
        error = self._http_error(400)
        with mock.patch.object(urllib.request, "urlopen", side_effect=error):
            self.assertEqual(watch_inbox.musicbrainz_lookup("Song", "Artist", 200.0), [])

    def test_lookup_makes_single_request_without_hidden_retry_loop(self):
        error = self._http_error(503)
        with mock.patch.object(urllib.request, "urlopen", side_effect=error) as urlopen:
            with self.assertRaises(watch_inbox.MusicBrainzUnavailable):
                watch_inbox.musicbrainz_lookup("Song", "Artist", 200.0)
        self.assertEqual(urlopen.call_count, 1)

    def test_lookup_keeps_rate_spacing_wait_between_requests(self):
        watch_inbox._last_mb_request = time.monotonic()
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps({"recordings": []}).encode("utf-8")
        with mock.patch.object(urllib.request, "urlopen", return_value=response) as urlopen:
            self.assertEqual(watch_inbox.musicbrainz_lookup("Song", "Artist", 200.0), [])
        self.assertEqual(urlopen.call_count, 1)
        self.sleep.assert_called_once()
        self.assertGreater(self.sleep.call_args[0][0], 0.0)
        self.assertLessEqual(self.sleep.call_args[0][0], 1.1)


class ProcessFileOutcomeTests(unittest.TestCase):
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
        patcher = mock.patch.object(library_import, "write_tags", side_effect=lambda path, meta: None)
        self.addCleanup(patcher.stop)
        patcher.start()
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

    def _process(self, move_intent=None):
        with contextlib.redirect_stdout(io.StringIO()):
            return watch_inbox.process_file(self.path, self.db, move_intent=move_intent)

    def _seed_existing_file(self, sha256, *, fingerprint=None):
        meta = {
            "title": "Song",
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
        version = classify_version("Song")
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

    def test_musicbrainz_unavailable_raises_retryable_error_and_leaves_no_rows(self):
        self._patch(
            "musicbrainz_lookup",
            side_effect=watch_inbox.MusicBrainzUnavailable("MusicBrainz HTTP 429.", retry_after=45),
        )
        watch_inbox._seen[str(self.path)] = ((1, 1), 0)
        self.addCleanup(watch_inbox._seen.clear)

        with self.assertRaises(RetryableJobError) as ctx:
            self._process()

        error = ctx.exception
        self.assertEqual(error.code, "upstream_unavailable")
        self.assertEqual(error.summary, "MusicBrainz temporarily unavailable.")
        self.assertEqual(error.retry_after, 45)
        self.assertTrue(self.path.is_file())
        self.assertEqual(self.path.read_bytes(), b"audio-bytes")
        self.assertIn(str(self.path), watch_inbox._seen)
        self.assertEqual([p for p in self.quarantine.rglob("*") if p.is_file()], [])
        for table in ("review_queue", "recordings", "files", "import_history", "duplicate_checks", "artists"):
            self.assertEqual(self.db.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0, table)

    def test_imported_returns_outcome_with_identifiers_and_invokes_move_intent(self):
        self._patch("musicbrainz_lookup", return_value=[make_candidate()])
        events = []

        def move_intent(source, destination, kind, metadata):
            events.append((Path(source), Path(destination), kind, metadata))
            self.assertTrue(Path(source).is_file())
            self.assertFalse(Path(destination).exists())

        result = self._process(move_intent=move_intent)

        expected = self.library / "Artist/2020 - Album/01 Song.flac"
        recording = self.db.conn.execute("SELECT * FROM recordings").fetchone()
        file_row = self.db.conn.execute("SELECT * FROM files").fetchone()
        self.assertEqual(result["outcome"], "imported")
        self.assertEqual(result["recording_id"], recording["id"])
        self.assertEqual(result["file_id"], file_row["id"])
        self.assertEqual(result["library_path"], "Artist/2020 - Album/01 Song.flac")
        self.assertNotIn("review_id", result)
        self.assertEqual(events, [(self.path, expected, "library", None)])
        self.assertFalse(self.path.exists())
        self.assertTrue(expected.is_file())

    def test_manual_imported_returns_manual_outcome_with_identifiers(self):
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

        result = self._process()

        recording = self.db.conn.execute("SELECT * FROM recordings").fetchone()
        file_row = self.db.conn.execute("SELECT * FROM files").fetchone()
        self.assertEqual(result["outcome"], "imported_manual")
        self.assertEqual(result["recording_id"], recording["id"])
        self.assertEqual(result["file_id"], file_row["id"])
        self.assertEqual(result["library_path"], file_row["path"])

    def test_metadata_review_returns_outcome_with_review_id_and_quarantine_move_intent(self):
        self._patch("musicbrainz_lookup", return_value=[])
        events = []

        def move_intent(source, destination, kind, metadata):
            events.append((Path(source), Path(destination), kind, metadata))
            self.assertTrue(Path(source).is_file())
            self.assertFalse(Path(destination).exists())

        result = self._process(move_intent=move_intent)

        row = self.db.conn.execute("SELECT * FROM review_queue").fetchone()
        self.assertEqual(result, {"outcome": "metadata_review", "review_id": row["id"]})
        expected = self.quarantine / "metadata_review" / self.path.name
        self.assertEqual(events, [(self.path, expected, "metadata_review", {"outcome": "metadata_review"})])
        self.assertFalse(self.path.exists())
        self.assertTrue(expected.is_file())

    def test_duplicate_exact_returns_outcome_with_matched_identifiers(self):
        existing = self._seed_existing_file(self.digest)
        self._patch("import_to_library", side_effect=AssertionError("duplicate must not import"))

        result = self._process()

        self.assertEqual(
            result,
            {
                "outcome": "duplicate_exact",
                "file_id": existing["file_id"],
                "recording_id": existing["recording_id"],
            },
        )
        self.assertTrue((self.quarantine / "duplicate_exact" / self.path.name).is_file())

    def test_decode_failed_returns_outcome_with_review_id(self):
        self._patch("validate_audio", side_effect=RuntimeError("decode failed"))

        result = self._process()

        row = self.db.conn.execute("SELECT * FROM review_queue").fetchone()
        self.assertEqual(result, {"outcome": "decode_failed", "review_id": row["id"]})

    def test_version_collision_returns_review_outcome(self):
        self._seed_existing_file("b" * 64, fingerprint=b"\xff\xff\xff\xff" * 100)
        self._patch("musicbrainz_lookup", return_value=[make_candidate()])

        result = self._process()

        row = self.db.conn.execute("SELECT * FROM review_queue").fetchone()
        self.assertEqual(result, {"outcome": "review_version_collision", "review_id": row["id"]})

    def test_import_failure_quarantines_and_returns_outcome(self):
        self._patch("musicbrainz_lookup", return_value=[make_candidate()])
        self._patch("import_to_library", side_effect=RuntimeError("disk full"))

        result = self._process()

        row = self.db.conn.execute("SELECT * FROM review_queue").fetchone()
        self.assertEqual(result, {"outcome": "import_failed", "review_id": row["id"]})
        self.assertTrue((self.quarantine / "import_failed" / self.path.name).is_file())

    def test_import_failure_after_source_move_returns_outcome(self):
        self._patch("musicbrainz_lookup", return_value=[make_candidate()])

        def failing_import(source, meta, library_root, before_move=None):
            Path(source).unlink()
            raise RuntimeError("move failed after unlink")

        self._patch("import_to_library", side_effect=failing_import)

        result = self._process()

        self.assertEqual(result, {"outcome": "import_failed_after_move"})
        history = self.db.conn.execute("SELECT outcome FROM import_history ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(history["outcome"], "import_failed_after_move")

    def test_quarantine_move_intent_failure_leaves_source_untouched(self):
        self._patch("validate_audio", side_effect=RuntimeError("decode failed"))

        def failing_intent(source, destination, kind, metadata):
            raise RuntimeError("intent failed")

        with self.assertRaises(RuntimeError):
            self._process(move_intent=failing_intent)

        self.assertTrue(self.path.is_file())
        self.assertEqual(self.path.read_bytes(), b"audio-bytes")
        self.assertEqual([p for p in self.quarantine.rglob("*") if p.is_file()], [])
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM review_queue").fetchone()[0], 0)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM import_history").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
