import contextlib
import io
import json
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import job_runtime
import library_import
import watch_inbox
from catalog_core import CatalogDB

STAMP = "2026-01-01T00:00:00+00:00"


def _after(seconds, base=STAMP):
    return (datetime.fromisoformat(base) + timedelta(seconds=seconds)).isoformat(timespec="seconds")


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


class WorkerLoopTestsBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.inbox = self.root / "inbox"
        self.library = self.root / "library"
        self.quarantine = self.root / "quarantine"
        self.database_dir = self.root / "database"
        self.config_dir = self.root / "config"
        for directory in (self.inbox, self.library, self.quarantine, self.database_dir, self.config_dir):
            directory.mkdir(parents=True, exist_ok=True)
        for name, value in (
            ("INBOX", self.inbox),
            ("LIBRARY", self.library),
            ("QUARANTINE", self.quarantine),
            ("DATABASE_DIR", self.database_dir),
            ("CONFIG_DIR", self.config_dir),
        ):
            patcher = mock.patch.object(watch_inbox, name, new=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(watch_inbox, "_seen", {})
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(watch_inbox, "_last_mb_request", 0.0)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.db = CatalogDB(self.database_dir / "catalog.sqlite3")
        self.addCleanup(self.db.close)
        patcher = mock.patch.object(library_import, "write_tags", side_effect=lambda path, meta: None)
        patcher.start()
        self.addCleanup(patcher.stop)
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

    def _register(self, worker_id="worker-a", now=STAMP):
        job_runtime.register_worker(self.db, worker_id, now=now)

    def _run(self, *, ready_paths=None, now=STAMP, worker_id="worker-a", max_jobs=20, heartbeat=None):
        return watch_inbox.run_worker_iteration(
            self.db,
            worker_id=worker_id,
            inbox_root=self.inbox,
            library_root=self.library,
            quarantine_root=self.quarantine,
            ready_paths=ready_paths,
            now=now,
            max_jobs=max_jobs,
            heartbeat=heartbeat,
        )

    def _job(self, job_id):
        row = self.db.conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return dict(row) if row is not None else None

    def _issue_job(self, path, *, now=STAMP, logical=None, size=None, mtime_ns=None):
        stat = path.stat() if size is None or mtime_ns is None else None
        logical = logical or f"inbox/{path.relative_to(self.inbox).as_posix()}"
        return job_runtime.enqueue_ingest_job(
            self.db,
            inbox_path=logical,
            size=stat.st_size if size is None else size,
            mtime_ns=stat.st_mtime_ns if mtime_ns is None else mtime_ns,
            source="watcher",
            now=now,
        )


class WorkerLoopIngestTests(WorkerLoopTestsBase):
    def test_iteration_enqueues_stable_file_once_and_changed_mtime_creates_new_snapshot(self):
        self._patch("musicbrainz_lookup", return_value=[make_candidate()])
        first = self._run(ready_paths=[self.path], max_jobs=0)
        self.assertEqual(len(first["enqueued"]), 1)
        job_id = first["enqueued"][0]
        job = self._job(job_id)
        stat = self.path.stat()
        self.assertEqual(job["type"], "ingest.process")
        self.assertEqual(job["status"], "queued")
        self.assertEqual(job["entity_type"], "inbox_file")
        self.assertEqual(
            job["entity_id"],
            f"inbox/{self.path.name}|{stat.st_size}|{stat.st_mtime_ns}",
        )
        payload = json.loads(job["payload_json"])
        self.assertEqual(payload["inbox_path"], f"inbox/{self.path.name}")
        self.assertEqual(payload["size"], stat.st_size)
        self.assertEqual(payload["mtime_ns"], stat.st_mtime_ns)
        self.assertNotIn(str(self.root), job["payload_json"])
        self.assertNotIn(str(self.inbox), job["payload_json"])

        second = self._run(ready_paths=[self.path], max_jobs=0, now=_after(1))
        self.assertEqual(second["enqueued"], [])
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 1)

        processed = self._run(ready_paths=[], max_jobs=5, now=_after(2))
        self.assertEqual(len(processed["processed"]), 1)
        self.assertEqual(processed["processed"][0]["status"], "succeeded")
        self.assertTrue((self.library / "Artist/2020 - Album/01 Song.flac").is_file())
        self.assertFalse(self.path.exists())

        self.path.write_bytes(b"audio-bytes")
        new_stat = self.path.stat()
        os.utime(self.path, ns=(new_stat.st_atime_ns, new_stat.st_mtime_ns + 5_000_000_000))
        changed = self._run(ready_paths=[self.path], max_jobs=0, now=_after(3))
        self.assertEqual(len(changed["enqueued"]), 1)
        job2 = self._job(changed["enqueued"][0])
        self.assertNotEqual(job["entity_id"], job2["entity_id"])
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 2)

    def test_transient_musicbrainz_retry_after_persists_then_due_retry_succeeds_once(self):
        self._register()
        mb = self._patch(
            "musicbrainz_lookup",
            side_effect=watch_inbox.MusicBrainzUnavailable("MusicBrainz HTTP 429.", retry_after=60),
        )
        first = self._run(ready_paths=[self.path], now=STAMP)
        self.assertEqual(len(first["enqueued"]), 1)
        job_id = first["enqueued"][0]
        self.assertEqual(len(first["processed"]), 1)
        self.assertEqual(first["processed"][0]["status"], "failed_retryable")
        job = self._job(job_id)
        self.assertEqual(job["status"], "failed_retryable")
        self.assertEqual(job["error_code"], "upstream_unavailable")
        self.assertEqual(job["error_summary"], "MusicBrainz temporarily unavailable.")
        self.assertEqual(job["attempt_count"], 1)
        self.assertEqual(job["next_run_at"], _after(60))
        self.assertIsNone(job["lease_until"])
        self.assertTrue(self.path.is_file())
        self.assertEqual(self.path.read_bytes(), b"audio-bytes")
        for table in ("recordings", "files", "review_queue", "import_history"):
            self.assertEqual(self.db.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0, table)
        attempt = self.db.conn.execute(
            "SELECT * FROM job_attempts WHERE job_id=? ORDER BY id DESC LIMIT 1", (job_id,)
        ).fetchone()
        self.assertEqual(attempt["status"], "failed_retryable")
        self.assertEqual(attempt["error_code"], "upstream_unavailable")

        before_due = self._run(ready_paths=[self.path], now=_after(59))
        self.assertEqual(before_due["promoted"], [])
        self.assertEqual(before_due["processed"], [])
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 1)
        self.assertEqual(self._job(job_id)["attempt_count"], 1)

        mb.side_effect = None
        mb.return_value = [make_candidate()]
        due = self._run(ready_paths=[self.path], now=_after(60))
        self.assertEqual(due["promoted"], [job_id])
        self.assertEqual(len(due["processed"]), 1)
        self.assertEqual(due["processed"][0]["status"], "succeeded")
        job = self._job(job_id)
        self.assertEqual(job["status"], "succeeded")
        self.assertEqual(job["attempt_count"], 2)
        self.assertIsNone(job["next_run_at"])
        self.assertIsNone(job["lease_until"])
        self.assertIsNone(job["error_code"])
        result_payload = json.loads(job["result_json"])
        self.assertEqual(result_payload["outcome"], "imported")
        self.assertEqual(result_payload["inbox_path"], f"inbox/{self.path.name}")
        self.assertEqual(result_payload["library_path"], "library/Artist/2020 - Album/01 Song.flac")
        self.assertNotIn(str(self.root), job["result_json"])
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM recordings").fetchone()[0], 1)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 1)
        self.assertEqual(self.db.conn.execute("SELECT outcome FROM import_history").fetchone()[0], "imported")
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 1)
        self.assertTrue((self.library / "Artist/2020 - Album/01 Song.flac").is_file())
        self.assertFalse(self.path.exists())
        heartbeat = self.db.conn.execute(
            "SELECT * FROM worker_heartbeats WHERE worker_id='worker-a'"
        ).fetchone()
        self.assertEqual(heartbeat["last_success_job_id"], job_id)
        self.assertEqual(heartbeat["last_success_job_type"], "ingest.process")
        self.assertEqual(heartbeat["last_success_at"], _after(60))
        self.assertEqual(heartbeat["status"], "idle")
        audit_details = self.db.conn.execute(
            "SELECT safe_details_json FROM audit_events ORDER BY id DESC LIMIT 1"
        ).fetchone()[0]
        self.assertNotIn(str(self.root), audit_details)

    def test_timeout_retryable_and_exhausted_attempts_terminal_without_reenqueue(self):
        self._register()
        self._patch(
            "musicbrainz_lookup",
            side_effect=watch_inbox.MusicBrainzUnavailable("MusicBrainz request failed: TimeoutError."),
        )
        first = self._run(ready_paths=[self.path], now=STAMP)
        job_id = first["enqueued"][0]
        job = self._job(job_id)
        self.assertEqual(job["status"], "failed_retryable")
        self.assertEqual(job["error_code"], "upstream_unavailable")
        self.assertEqual(job["attempt_count"], 1)
        self.assertIsNotNone(job["next_run_at"])
        self.assertGreater(job["next_run_at"], STAMP)
        self.assertTrue(self.path.is_file())
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM recordings").fetchone()[0], 0)

        other = self.inbox / "Timeout - Song.flac"
        other.write_bytes(b"timeout-audio")
        with mock.patch.dict(os.environ, {"MUSIC_INGEST_MAX_ATTEMPTS": "1"}):
            exhausted = self._run(ready_paths=[other], now=STAMP)
        self.assertEqual(len(exhausted["enqueued"]), 1)
        other_id = exhausted["enqueued"][0]
        self.assertEqual(exhausted["processed"][0]["status"], "failed_terminal")
        other_job = self._job(other_id)
        self.assertEqual(other_job["status"], "failed_terminal")
        self.assertEqual(other_job["error_code"], "upstream_unavailable")
        self.assertEqual(other_job["attempt_count"], 1)
        self.assertTrue(other.is_file())
        self.assertEqual(other.read_bytes(), b"timeout-audio")

        later = self._run(ready_paths=[other], now=_after(12 * 3600), max_jobs=0)
        self.assertEqual(later["enqueued"], [])
        same_snapshot = self.db.conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE type='ingest.process' AND entity_id LIKE ?",
            ("inbox/Timeout - Song.flac|%",),
        ).fetchone()[0]
        self.assertEqual(same_snapshot, 1)
        self.assertEqual(self._job(other_id)["status"], "failed_terminal")

    def test_metadata_review_outcome_succeeds_job_and_updates_last_success(self):
        self._register()
        self._patch("musicbrainz_lookup", return_value=[])
        result = self._run(ready_paths=[self.path], now=STAMP)
        job_id = result["enqueued"][0]
        self.assertEqual(len(result["processed"]), 1)
        self.assertEqual(result["processed"][0]["status"], "succeeded")
        job = self._job(job_id)
        self.assertEqual(job["status"], "succeeded")
        payload = json.loads(job["result_json"])
        review = self.db.conn.execute("SELECT * FROM review_queue").fetchone()
        self.assertEqual(payload["outcome"], "metadata_review")
        self.assertEqual(payload["review_id"], review["id"])
        self.assertEqual(payload["inbox_path"], f"inbox/{self.path.name}")
        self.assertNotIn(str(self.root), job["result_json"])
        self.assertEqual(review["reason"], "metadata_review")
        self.assertEqual(review["inbox_path"], f"inbox/{self.path.name}")
        self.assertTrue((self.quarantine / "metadata_review" / self.path.name).is_file())
        self.assertFalse(self.path.exists())
        history = self.db.conn.execute(
            "SELECT outcome FROM import_history ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(history["outcome"], "metadata_review")
        heartbeat = self.db.conn.execute(
            "SELECT * FROM worker_heartbeats WHERE worker_id='worker-a'"
        ).fetchone()
        self.assertEqual(heartbeat["last_success_job_id"], job_id)
        self.assertEqual(heartbeat["last_success_job_type"], "ingest.process")
        self.assertEqual(heartbeat["last_success_at"], STAMP)
        self.assertEqual(heartbeat["status"], "idle")

    def test_unexpected_handler_error_quarantines_internal_error_and_fails_terminal_once(self):
        self._register()
        self._patch("process_file", side_effect=RuntimeError("boom at /secret/host/path"))
        result = self._run(ready_paths=[self.path], now=STAMP)
        self.assertEqual(len(result["processed"]), 1)
        job_id = result["enqueued"][0]
        self.assertEqual(result["processed"][0]["status"], "failed_terminal")
        job = self._job(job_id)
        self.assertEqual(job["status"], "failed_terminal")
        self.assertEqual(job["error_code"], "internal_error")
        self.assertNotIn("/secret", job["error_summary"])
        self.assertNotIn(str(self.root), job["error_summary"])
        self.assertIsNone(job["result_json"])
        quarantined = self.quarantine / "internal_error" / self.path.name
        self.assertTrue(quarantined.is_file())
        self.assertFalse(self.path.exists())
        self.assertEqual(quarantined.read_bytes(), b"audio-bytes")
        review = self.db.conn.execute("SELECT * FROM review_queue").fetchone()
        self.assertEqual(review["reason"], "internal_error")
        details = json.loads(review["details_json"])
        self.assertEqual(details.get("error_type"), "RuntimeError")
        self.assertNotIn("/secret", review["details_json"])
        history = self.db.conn.execute(
            "SELECT outcome FROM import_history ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(history["outcome"], "internal_error")
        events_before = [
            row["event"]
            for row in self.db.conn.execute(
                "SELECT event FROM job_events WHERE job_id=? ORDER BY id", (job_id,)
            ).fetchall()
        ]
        audits_before = self.db.conn.execute(
            "SELECT COUNT(*) FROM audit_events WHERE job_id=?", (job_id,)
        ).fetchone()[0]
        repeated = watch_inbox.process_ingest_job(
            self.db,
            job_id,
            "worker-a",
            inbox_root=self.inbox,
            library_root=self.library,
            quarantine_root=self.quarantine,
            now=_after(5),
        )
        self.assertEqual(repeated["status"], "rejected")
        events_after = [
            row["event"]
            for row in self.db.conn.execute(
                "SELECT event FROM job_events WHERE job_id=? ORDER BY id", (job_id,)
            ).fetchall()
        ]
        self.assertEqual(events_after, events_before)
        self.assertEqual(
            self.db.conn.execute(
                "SELECT COUNT(*) FROM audit_events WHERE job_id=?", (job_id,)
            ).fetchone()[0],
            audits_before,
        )
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM review_queue").fetchone()[0], 1)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM import_history").fetchone()[0], 1)

    def test_legacy_active_ingest_job_blocks_enqueue_and_is_processed_once(self):
        self._register()
        legacy_id = "job_legacy_ingest"
        logical = f"inbox/{self.path.name}"
        self.db.conn.execute(
            "INSERT INTO jobs(id, type, status, payload_json, entity_type, entity_id, "
            "created_at, updated_at) VALUES(?, 'ingest.process', 'queued', ?, 'inbox', ?, ?, ?)",
            (legacy_id, json.dumps({"inbox_path": logical}), logical, STAMP, STAMP),
        )
        self.db.conn.commit()
        first = self._run(ready_paths=[self.path], now=STAMP, max_jobs=0)
        self.assertEqual(first["enqueued"], [])
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 1)
        self._patch("musicbrainz_lookup", return_value=[make_candidate()])
        second = self._run(ready_paths=[self.path], now=STAMP)
        self.assertEqual(len(second["processed"]), 1)
        self.assertEqual(second["processed"][0]["job_id"], legacy_id)
        self.assertEqual(second["processed"][0]["status"], "succeeded")
        job = self._job(legacy_id)
        self.assertEqual(job["status"], "succeeded")
        self.assertEqual(job["entity_id"], logical)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 1)
        self.assertTrue((self.library / "Artist/2020 - Album/01 Song.flac").is_file())
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM recordings").fetchone()[0], 1)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 1)

    def test_invalid_logical_payload_traversal_fails_terminal_without_touching_files(self):
        self._register()
        outside = self.root / "outside.flac"
        outside.write_bytes(b"outside-bytes")
        job_id = "job_traversal"
        self.db.conn.execute(
            "INSERT INTO jobs(id, type, status, payload_json, entity_type, entity_id, "
            "created_at, updated_at) VALUES(?, 'ingest.process', 'queued', ?, "
            "'inbox_file', 'inbox/../outside.flac', ?, ?)",
            (
                job_id,
                json.dumps({"inbox_path": "inbox/../outside.flac"}),
                STAMP,
                STAMP,
            ),
        )
        self.db.conn.commit()
        result = self._run(ready_paths=[], now=STAMP)
        self.assertEqual(len(result["processed"]), 1)
        self.assertEqual(result["processed"][0]["status"], "failed_terminal")
        self.assertEqual(result["processed"][0]["error_code"], "invalid_job_payload")
        self.assertEqual(self._job(job_id)["status"], "failed_terminal")
        self.assertEqual(outside.read_bytes(), b"outside-bytes")
        self.assertTrue(self.path.is_file())
        self.assertEqual([p for p in self.library.rglob("*") if p.is_file()], [])
        self.assertEqual([p for p in self.quarantine.rglob("*") if p.is_file()], [])

    def test_seed_only_flag_does_not_register_worker_or_enqueue_jobs(self):
        with contextlib.redirect_stdout(io.StringIO()):
            exit_code = watch_inbox.main(["--seed-only"])
        self.assertEqual(exit_code, 0)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM worker_heartbeats").fetchone()[0], 0
        )

    def test_post_move_exception_defers_to_reconciliation_and_rolls_back_before_retry(self):
        self._register()
        self._patch("musicbrainz_lookup", return_value=[make_candidate()])
        job_id = self._issue_job(self.path)
        with mock.patch.object(
            self.db, "record_import", side_effect=RuntimeError("boom after move")
        ):
            first = self._run(ready_paths=[], now=STAMP)
        self.assertEqual(len(first["processed"]), 1)
        self.assertEqual(first["processed"][0]["status"], "failed_retryable")
        job = self._job(job_id)
        self.assertEqual(job["status"], "failed_retryable")
        intent = json.loads(job["result_json"])
        self.assertEqual(intent["step"], "moving")
        self.assertEqual(
            intent["destination"], "library/Artist/2020 - Album/01 Song.flac"
        )
        self.assertEqual(job["next_run_at"], STAMP)
        library_file = self.library / "Artist/2020 - Album/01 Song.flac"
        self.assertTrue(library_file.is_file())
        self.assertFalse(self.path.exists())
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM recordings").fetchone()[0], 0
        )

        self._patch("musicbrainz_lookup", return_value=[make_candidate()])
        second = self._run(ready_paths=[], now=_after(1))
        self.assertEqual(len(second["ingest_reconciled"]), 1)
        self.assertEqual(second["ingest_reconciled"][0]["action"], "rolled_back")
        self.assertEqual(len(second["processed"]), 1)
        self.assertEqual(second["processed"][0]["status"], "succeeded")
        job = self._job(job_id)
        self.assertEqual(job["status"], "succeeded")
        self.assertTrue(library_file.is_file())
        self.assertFalse(self.path.exists())
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM recordings").fetchone()[0], 1
        )
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 1
        )
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM import_history").fetchone()[0], 1
        )
        self.assertEqual([p for p in self.library.rglob("*.flac")], [library_file])

    def test_post_move_failure_exhausts_attempts_terminal_with_source_preserved(self):
        self._register()
        self._patch("musicbrainz_lookup", return_value=[make_candidate()])
        job_id = self._issue_job(self.path)
        self.db.conn.execute("UPDATE jobs SET max_attempts=2 WHERE id=?", (job_id,))
        self.db.conn.commit()
        library_file = self.library / "Artist/2020 - Album/01 Song.flac"
        with mock.patch.object(
            self.db, "record_import", side_effect=RuntimeError("boom after move")
        ):
            first = self._run(ready_paths=[], now=STAMP)
            self.assertEqual(first["processed"][0]["status"], "failed_retryable")
            job = self._job(job_id)
            self.assertEqual(job["status"], "failed_retryable")
            self.assertEqual(job["attempt_count"], 1)
            self.assertEqual(job["next_run_at"], STAMP)

            second = self._run(ready_paths=[], now=_after(1))
            self.assertEqual(len(second["ingest_reconciled"]), 1)
            self.assertEqual(second["ingest_reconciled"][0]["action"], "rolled_back")
            self.assertEqual(second["processed"][0]["status"], "failed_terminal")
            self.assertEqual(second["processed"][0]["error_code"], "internal_error")

        job = self._job(job_id)
        self.assertEqual(job["status"], "failed_terminal")
        self.assertEqual(job["error_code"], "internal_error")
        self.assertEqual(job["attempt_count"], 2)
        self.assertIsNone(job["next_run_at"])
        self.assertEqual(job["finished_at"], _after(1))
        preserved = [path for path in (self.path, library_file) if path.is_file()]
        self.assertEqual(len(preserved), 1)
        self.assertEqual(preserved[0].read_bytes(), b"audio-bytes")
        attempts = [
            (row["attempt_number"], row["status"], row["error_code"])
            for row in self.db.conn.execute(
                "SELECT attempt_number, status, error_code FROM job_attempts "
                "WHERE job_id=? ORDER BY id",
                (job_id,),
            ).fetchall()
        ]
        self.assertEqual(
            attempts,
            [
                (1, "failed_retryable", "internal_error"),
                (2, "failed_terminal", "internal_error"),
            ],
        )
        later = self._run(ready_paths=[], now=_after(2))
        self.assertEqual(later["processed"], [])
        self.assertEqual(later["ingest_reconciled"], [])
        self.assertEqual(self._job(job_id)["status"], "failed_terminal")
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM recordings").fetchone()[0], 0
        )

    def test_catalog_import_committed_before_history_crash_reconciles_as_success(self):
        self._register()
        job_id = self._issue_job(self.path)
        self._patch("musicbrainz_lookup", return_value=[make_candidate()])

        def crash_before_history(*args, **kwargs):
            raise RuntimeError("crash before history commit")

        with mock.patch.object(CatalogDB, "add_history", side_effect=crash_before_history):
            first = self._run(ready_paths=[], now=STAMP)
        self.assertEqual(len(first["processed"]), 1)
        self.assertEqual(first["processed"][0]["status"], "failed_retryable")
        job = self._job(job_id)
        self.assertEqual(job["status"], "failed_retryable")
        self.assertEqual(json.loads(job["result_json"])["step"], "moving")
        library_file = self.library / "Artist/2020 - Album/01 Song.flac"
        self.assertTrue(library_file.is_file())
        self.assertFalse(self.path.exists())
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 1
        )
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM import_history").fetchone()[0], 0
        )

        second = self._run(ready_paths=[], now=_after(1))
        self.assertEqual(len(second["ingest_reconciled"]), 1)
        reconciled = second["ingest_reconciled"][0]
        self.assertEqual(reconciled["status"], "succeeded")
        self.assertEqual(reconciled["action"], "reconciled_success")
        self.assertEqual(second["processed"], [])
        job = self._job(job_id)
        self.assertEqual(job["status"], "succeeded")
        result_payload = json.loads(job["result_json"])
        self.assertEqual(result_payload["outcome"], "imported")
        self.assertEqual(
            result_payload["library_path"], "library/Artist/2020 - Album/01 Song.flac"
        )
        self.assertTrue(library_file.is_file())
        self.assertFalse(self.path.exists())
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM recordings").fetchone()[0], 1
        )
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 1
        )
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM import_history").fetchone()[0], 1
        )
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM review_queue").fetchone()[0], 0
        )
        self.assertEqual([p for p in self.library.rglob("*.flac")], [library_file])
        self.assertEqual([p for p in self.quarantine.rglob("*") if p.is_file()], [])

    def test_internal_error_completion_after_crash_fails_terminal_not_succeeded(self):
        self._register()
        job_id = self._issue_job(self.path)
        self._patch("process_file", side_effect=RuntimeError("boom"))
        original_fail = watch_inbox._fail_ingest_job

        def crash_before_terminal(*args, **kwargs):
            if args[3] == "internal_error" and not kwargs.get("retryable"):
                raise RuntimeError("crash before terminal failure")
            return original_fail(*args, **kwargs)

        with mock.patch.object(
            watch_inbox, "_fail_ingest_job", side_effect=crash_before_terminal
        ):
            first = self._run(ready_paths=[], now=STAMP)
        self.assertEqual(len(first["processed"]), 1)
        self.assertEqual(first["processed"][0]["status"], "error")
        job = self._job(job_id)
        self.assertEqual(job["status"], "running")
        self.assertEqual(json.loads(job["result_json"])["step"], "moving")
        quarantined = self.quarantine / "internal_error" / self.path.name
        self.assertTrue(quarantined.is_file())
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM review_queue").fetchone()[0], 1
        )
        history = self.db.conn.execute(
            "SELECT outcome FROM import_history ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(history["outcome"], "internal_error")

        recovered = watch_inbox.recover_worker_state(
            self.db,
            worker_id="worker-new",
            inbox_root=self.inbox,
            library_root=self.library,
            quarantine_root=self.quarantine,
            now=_after(1),
        )
        self.assertEqual(len(recovered["ingest_reconciled"]), 1)
        result = recovered["ingest_reconciled"][0]
        self.assertEqual(result["status"], "failed_terminal")
        self.assertEqual(result["error_code"], "internal_error")
        job = self._job(job_id)
        self.assertEqual(job["status"], "failed_terminal")
        self.assertEqual(job["error_code"], "internal_error")
        self.assertIsNone(job["result_json"])
        self.assertTrue(quarantined.is_file())
        self.assertFalse(self.path.exists())
        self.assertEqual(
            [p for p in self.library.rglob("*") if p.is_file()], []
        )
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM review_queue").fetchone()[0], 1
        )
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM import_history").fetchone()[0], 1
        )
        later = self._run(ready_paths=[], now=_after(2))
        self.assertEqual(later["processed"], [])
        self.assertEqual(later["ingest_reconciled"], [])
        self.assertEqual(self._job(job_id)["status"], "failed_terminal")

    def test_explicit_roots_override_module_globals_for_import(self):
        decoy_inbox = self.root / "decoy-inbox"
        decoy_library = self.root / "decoy-library"
        decoy_quarantine = self.root / "decoy-quarantine"
        for directory in (decoy_inbox, decoy_library, decoy_quarantine):
            directory.mkdir(parents=True, exist_ok=True)
        self._register()
        self._patch("musicbrainz_lookup", return_value=[make_candidate()])
        with mock.patch.object(watch_inbox, "INBOX", decoy_inbox), \
                mock.patch.object(watch_inbox, "LIBRARY", decoy_library), \
                mock.patch.object(watch_inbox, "QUARANTINE", decoy_quarantine):
            imported = self._run(ready_paths=[self.path], now=STAMP)
        self.assertEqual(imported["processed"][0]["status"], "succeeded")
        library_file = self.library / "Artist/2020 - Album/01 Song.flac"
        self.assertTrue(library_file.is_file())
        self.assertFalse(self.path.exists())
        self.assertEqual([p for p in decoy_library.rglob("*") if p.is_file()], [])
        self.assertEqual([p for p in decoy_inbox.rglob("*") if p.is_file()], [])

    def test_explicit_roots_override_module_globals_for_quarantine(self):
        decoy_inbox = self.root / "decoy-inbox"
        decoy_library = self.root / "decoy-library"
        decoy_quarantine = self.root / "decoy-quarantine"
        for directory in (decoy_inbox, decoy_library, decoy_quarantine):
            directory.mkdir(parents=True, exist_ok=True)
        self._register()
        review_path = self.inbox / "Review - Song.flac"
        review_path.write_bytes(b"review-bytes")
        self._patch("musicbrainz_lookup", return_value=[])
        with mock.patch.object(watch_inbox, "INBOX", decoy_inbox), \
                mock.patch.object(watch_inbox, "LIBRARY", decoy_library), \
                mock.patch.object(watch_inbox, "QUARANTINE", decoy_quarantine):
            reviewed = self._run(ready_paths=[review_path], now=STAMP)
        self.assertEqual(reviewed["processed"][0]["status"], "succeeded")
        quarantined = self.quarantine / "metadata_review" / review_path.name
        self.assertTrue(quarantined.is_file())
        self.assertFalse(review_path.exists())
        self.assertEqual([p for p in decoy_quarantine.rglob("*") if p.is_file()], [])
        review = self.db.conn.execute(
            "SELECT * FROM review_queue ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(review["inbox_path"], f"inbox/{review_path.name}")
        self.assertEqual(review["quarantined_path"], str(quarantined))
        reason = json.loads(
            quarantined.with_name(quarantined.name + ".reason.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(reason["original_path"], f"inbox/{review_path.name}")
        self.assertEqual(
            reason["quarantined_path"],
            f"quarantine/metadata_review/{review_path.name}",
        )

    def test_enqueue_ready_files_skips_path_outside_inbox(self):
        outside = self.root / "outside.flac"
        outside.write_bytes(b"outside-bytes")
        created = watch_inbox.enqueue_ready_files(
            self.db, [outside, self.path], self.inbox, now=STAMP
        )
        self.assertEqual(len(created), 1)
        payload = json.loads(self._job(created[0])["payload_json"])
        self.assertEqual(payload["inbox_path"], f"inbox/{self.path.name}")
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 1
        )


class WorkerLoopRecoveryTests(WorkerLoopTestsBase):
    def test_startup_recovery_interrupts_unexpired_running_job_and_new_worker_retries(self):
        self._register("worker-old", now=STAMP)
        job_id = self._issue_job(self.path)
        self.assertIsNotNone(
            job_runtime.claim_next_job(self.db, "worker-old", lease_seconds=900, now=STAMP)
        )
        self.assertEqual(self._job(job_id)["lease_until"], _after(900))
        recovered = watch_inbox.recover_worker_state(
            self.db,
            worker_id="worker-new",
            inbox_root=self.inbox,
            library_root=self.library,
            quarantine_root=self.quarantine,
            now=_after(10),
        )
        job = self._job(job_id)
        self.assertEqual(job["status"], "failed_retryable")
        self.assertEqual(job["error_code"], "lease_expired")
        self.assertEqual(job["attempt_count"], 1)
        self.assertLessEqual(job["next_run_at"], _after(10))
        self.assertEqual(job_runtime.load_job(self.db, job_id)["result"], {})
        attempt = self.db.conn.execute(
            "SELECT * FROM job_attempts WHERE job_id=? ORDER BY id DESC LIMIT 1", (job_id,)
        ).fetchone()
        self.assertEqual(attempt["status"], "interrupted")
        self.assertEqual(self.path.read_bytes(), b"audio-bytes")
        self.assertEqual([item["job_id"] for item in recovered["recovered_jobs"]], [job_id])

        self._register("worker-new", now=_after(10))
        self._patch("musicbrainz_lookup", return_value=[make_candidate()])
        result = self._run(ready_paths=[], worker_id="worker-new", now=_after(10))
        self.assertEqual(result["promoted"], [job_id])
        self.assertEqual(len(result["processed"]), 1)
        self.assertEqual(result["processed"][0]["status"], "succeeded")
        job = self._job(job_id)
        self.assertEqual(job["status"], "succeeded")
        self.assertEqual(job["attempt_count"], 2)
        self.assertEqual(job["worker_id"], "worker-new")
        attempts = [
            row["status"]
            for row in self.db.conn.execute(
                "SELECT status FROM job_attempts WHERE job_id=? ORDER BY id", (job_id,)
            ).fetchall()
        ]
        self.assertEqual(attempts, ["interrupted", "succeeded"])
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM recordings").fetchone()[0], 1)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 1)

    def test_reconcile_after_history_commit_marks_succeeded_without_second_move(self):
        self._register()
        self._patch("musicbrainz_lookup", return_value=[make_candidate()])
        with mock.patch.object(
            watch_inbox, "finish_job_success", side_effect=RuntimeError("crash after history")
        ):
            result = self._run(ready_paths=[self.path], now=STAMP)
        self.assertEqual(len(result["processed"]), 1)
        self.assertEqual(result["processed"][0]["status"], "error")
        job_id = result["enqueued"][0]
        job = self._job(job_id)
        self.assertEqual(job["status"], "running")
        intent = json.loads(job["result_json"])
        self.assertEqual(intent["step"], "moving")
        self.assertEqual(intent["destination"], "library/Artist/2020 - Album/01 Song.flac")
        library_file = self.library / "Artist/2020 - Album/01 Song.flac"
        self.assertTrue(library_file.is_file())
        self.assertFalse(self.path.exists())
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM import_history").fetchone()[0], 1)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM recordings").fetchone()[0], 1)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 1)

        recovered = watch_inbox.recover_worker_state(
            self.db,
            worker_id="worker-new",
            inbox_root=self.inbox,
            library_root=self.library,
            quarantine_root=self.quarantine,
            now=_after(5),
        )
        self.assertEqual(recovered["recovered_jobs"], [])
        self.assertEqual(len(recovered["ingest_reconciled"]), 1)
        self.assertEqual(recovered["ingest_reconciled"][0]["job_id"], job_id)
        self.assertEqual(recovered["ingest_reconciled"][0]["status"], "succeeded")
        job = self._job(job_id)
        self.assertEqual(job["status"], "succeeded")
        result_payload = json.loads(job["result_json"])
        self.assertEqual(result_payload["outcome"], "imported")
        self.assertEqual(result_payload["library_path"], "library/Artist/2020 - Album/01 Song.flac")
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM recordings").fetchone()[0], 1)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 1)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM import_history").fetchone()[0], 1)
        self.assertTrue(library_file.is_file())
        self.assertFalse(self.path.exists())
        self.assertEqual(len(list(self.library.rglob("*.flac"))), 1)
        later = self._run(ready_paths=[], now=_after(10))
        self.assertEqual(later["processed"], [])
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM recordings").fetchone()[0], 1)

    def test_reconcile_rolls_back_library_move_and_retries_once(self):
        self._register()
        job_id = self._issue_job(self.path)
        self.assertIsNotNone(
            job_runtime.claim_next_job(self.db, "worker-a", lease_seconds=60, now=STAMP)
        )
        destination = self.library / "Artist/2020 - Album/01 Song.flac"
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(self.path.read_bytes())
        self.path.unlink()
        logical = f"inbox/{self.path.name}"
        job_runtime.record_move_intent(
            self.db,
            job_id,
            "worker-a",
            {
                "step": "moving",
                "source": logical,
                "inbox_path": logical,
                "destination": "library/Artist/2020 - Album/01 Song.flac",
                "kind": "library",
                "outcome": "imported",
            },
            now=STAMP,
        )
        results = watch_inbox.reconcile_ingest_moves(
            self.db,
            inbox_root=self.inbox,
            library_root=self.library,
            quarantine_root=self.quarantine,
            now=_after(5),
            only_due=False,
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["job_id"], job_id)
        self.assertEqual(results[0]["status"], "queued")
        self.assertEqual(results[0]["action"], "rolled_back")
        self.assertTrue(self.path.is_file())
        self.assertEqual(self.path.read_bytes(), b"audio-bytes")
        self.assertFalse(destination.exists())
        self.assertEqual([p for p in self.library.rglob("*") if p.is_file()], [])
        job = self._job(job_id)
        self.assertEqual(job["status"], "queued")
        self.assertIsNone(job["result_json"])
        self.assertIsNone(job["next_run_at"])
        self.assertIsNone(job["worker_id"])
        self.assertIsNone(job["lease_until"])
        attempt = self.db.conn.execute(
            "SELECT * FROM job_attempts WHERE job_id=? ORDER BY id DESC LIMIT 1", (job_id,)
        ).fetchone()
        self.assertEqual(attempt["status"], "failed_retryable")
        self.assertEqual(attempt["error_code"], "move_rolled_back")

        self._patch("musicbrainz_lookup", return_value=[make_candidate()])
        retry = self._run(ready_paths=[], now=_after(5))
        self.assertEqual(retry["processed"][0]["status"], "succeeded")
        job = self._job(job_id)
        self.assertEqual(job["status"], "succeeded")
        self.assertEqual(job["attempt_count"], 2)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM recordings").fetchone()[0], 1)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 1)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM import_history").fetchone()[0], 1)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 1)
        self.assertTrue(destination.is_file())
        self.assertFalse(self.path.exists())

    def test_reconcile_rolls_back_quarantine_move_removes_reason_file_and_retries(self):
        self._register()
        bad_path = self.inbox / "Bad - Song.flac"
        bad_path.write_bytes(b"bad-audio-bytes")
        job_id = self._issue_job(bad_path)
        self.assertIsNotNone(
            job_runtime.claim_next_job(self.db, "worker-a", lease_seconds=60, now=STAMP)
        )
        destination = self.quarantine / "metadata_review" / bad_path.name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(b"bad-audio-bytes")
        reason_file = destination.with_name(destination.name + ".reason.json")
        reason_file.write_text(json.dumps({"reason": "metadata_review"}), encoding="utf-8")
        bad_path.unlink()
        logical = f"inbox/{bad_path.name}"
        job_runtime.record_move_intent(
            self.db,
            job_id,
            "worker-a",
            {
                "step": "moving",
                "source": logical,
                "inbox_path": logical,
                "destination": f"quarantine/metadata_review/{bad_path.name}",
                "kind": "quarantine",
                "reason": "metadata_review",
                "outcome": "metadata_review",
            },
            now=STAMP,
        )
        results = watch_inbox.reconcile_ingest_moves(
            self.db,
            inbox_root=self.inbox,
            library_root=self.library,
            quarantine_root=self.quarantine,
            now=_after(5),
            only_due=False,
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["status"], "queued")
        self.assertEqual(results[0]["action"], "rolled_back")
        self.assertTrue(bad_path.is_file())
        self.assertEqual(bad_path.read_bytes(), b"bad-audio-bytes")
        self.assertFalse(destination.exists())
        self.assertFalse(reason_file.exists())
        self.assertEqual([p for p in self.quarantine.rglob("*") if p.is_file()], [])
        job = self._job(job_id)
        self.assertEqual(job["status"], "queued")
        self.assertIsNone(job["result_json"])

        self._patch("musicbrainz_lookup", return_value=[])
        retry = self._run(ready_paths=[], now=_after(5))
        self.assertEqual(retry["processed"][0]["status"], "succeeded")
        job = self._job(job_id)
        self.assertEqual(job["status"], "succeeded")
        result_payload = json.loads(job["result_json"])
        self.assertEqual(result_payload["outcome"], "metadata_review")
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM review_queue").fetchone()[0], 1)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM import_history").fetchone()[0], 1)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 1)

    def test_reconcile_marks_both_and_neither_existing_terminal_without_touching_files(self):
        self._register()
        for case in ("both", "neither"):
            with self.subTest(case=case):
                name = f"{case}.flac"
                source = self.inbox / name
                destination = self.library / "Artist" / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                if case == "both":
                    source.write_bytes(b"source-bytes")
                    destination.write_bytes(b"dest-bytes")
                job_id = self._issue_job(
                    source, now=_after(1), size=10 if case == "neither" else None,
                    mtime_ns=123 if case == "neither" else None,
                )
                self.assertIsNotNone(
                    job_runtime.claim_next_job(
                        self.db, "worker-a", lease_seconds=60, now=_after(1)
                    )
                )
                logical = f"inbox/{name}"
                job_runtime.record_move_intent(
                    self.db,
                    job_id,
                    "worker-a",
                    {
                        "step": "moving",
                        "source": logical,
                        "inbox_path": logical,
                        "destination": f"library/Artist/{name}",
                        "kind": "library",
                        "outcome": "imported",
                    },
                    now=_after(1),
                )
                results = watch_inbox.reconcile_ingest_moves(
                    self.db,
                    inbox_root=self.inbox,
                    library_root=self.library,
                    quarantine_root=self.quarantine,
                    now=_after(2),
                    only_due=False,
                )
                self.assertEqual(len(results), 1)
                self.assertEqual(results[0]["job_id"], job_id)
                self.assertEqual(results[0]["status"], "failed_terminal")
                self.assertEqual(results[0]["error_code"], "reconcile_required")
                job = self._job(job_id)
                self.assertEqual(job["status"], "failed_terminal")
                self.assertEqual(job["error_code"], "reconcile_required")
                self.assertIsNotNone(job["result_json"])
                if case == "both":
                    self.assertEqual(source.read_bytes(), b"source-bytes")
                    self.assertEqual(destination.read_bytes(), b"dest-bytes")
                else:
                    self.assertFalse(source.exists())
                    self.assertFalse(destination.exists())

    def test_due_failed_retryable_move_is_reconciled_before_promotion(self):
        self._register()
        job_id = self._issue_job(self.path)
        self.assertIsNotNone(
            job_runtime.claim_next_job(self.db, "worker-a", lease_seconds=60, now=STAMP)
        )
        destination = self.library / "Artist/2020 - Album/01 Song.flac"
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(self.path.read_bytes())
        self.path.unlink()
        logical = f"inbox/{self.path.name}"
        job_runtime.record_move_intent(
            self.db,
            job_id,
            "worker-a",
            {
                "step": "moving",
                "source": logical,
                "inbox_path": logical,
                "destination": "library/Artist/2020 - Album/01 Song.flac",
                "kind": "library",
                "outcome": "imported",
            },
            now=STAMP,
        )
        failed = job_runtime.fail_job(
            self.db,
            job_id,
            "worker-a",
            "move_failed",
            "Could not roll back ingest move to inbox.",
            retryable=True,
            retry_after=60,
            now=STAMP,
        )
        self.assertEqual(failed["status"], "failed_retryable")
        job = self._job(job_id)
        self.assertEqual(job["status"], "failed_retryable")
        self.assertEqual(job["next_run_at"], _after(60))
        self.assertEqual(json.loads(job["result_json"])["step"], "moving")

        self._patch("musicbrainz_lookup", return_value=[make_candidate()])
        due = self._run(ready_paths=[], now=_after(60))
        self.assertEqual(due["promoted"], [])
        self.assertEqual(len(due["ingest_reconciled"]), 1)
        self.assertEqual(due["ingest_reconciled"][0]["action"], "rolled_back")
        self.assertEqual(len(due["processed"]), 1)
        self.assertEqual(due["processed"][0]["status"], "succeeded")
        job = self._job(job_id)
        self.assertEqual(job["status"], "succeeded")
        self.assertTrue(destination.is_file())
        self.assertFalse(self.path.exists())
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM recordings").fetchone()[0], 1
        )
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 1
        )
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM import_history").fetchone()[0], 1
        )

    def test_repeated_rollback_failure_reschedules_backoff_and_records_failure(self):
        self._register()
        job_id = self._issue_job(self.path)
        self.assertIsNotNone(
            job_runtime.claim_next_job(self.db, "worker-a", lease_seconds=60, now=STAMP)
        )
        destination = self.library / "Artist/2020 - Album/01 Song.flac"
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(self.path.read_bytes())
        self.path.unlink()
        logical = f"inbox/{self.path.name}"
        job_runtime.record_move_intent(
            self.db,
            job_id,
            "worker-a",
            {
                "step": "moving",
                "source": logical,
                "inbox_path": logical,
                "destination": "library/Artist/2020 - Album/01 Song.flac",
                "kind": "library",
                "outcome": "imported",
            },
            now=STAMP,
        )
        with mock.patch.object(job_runtime.random, "random", return_value=0.0):
            with mock.patch.object(
                watch_inbox, "safe_move", side_effect=OSError("disk full")
            ):
                first = watch_inbox.reconcile_ingest_moves(
                    self.db,
                    inbox_root=self.inbox,
                    library_root=self.library,
                    quarantine_root=self.quarantine,
                    now=STAMP,
                    only_due=False,
                )
            self.assertEqual(first[0]["status"], "failed_retryable")
            job = self._job(job_id)
            self.assertEqual(job["status"], "failed_retryable")
            first_next = job["next_run_at"]
            self.assertEqual(first_next, _after(30))
            audits_before = self.db.conn.execute(
                "SELECT COUNT(*) FROM audit_events WHERE job_id=?", (job_id,)
            ).fetchone()[0]
            events_before = self.db.conn.execute(
                "SELECT COUNT(*) FROM job_events WHERE job_id=?", (job_id,)
            ).fetchone()[0]

            with mock.patch.object(
                watch_inbox, "safe_move", side_effect=OSError("disk full")
            ):
                second = watch_inbox.reconcile_ingest_moves(
                    self.db,
                    inbox_root=self.inbox,
                    library_root=self.library,
                    quarantine_root=self.quarantine,
                    now=_after(5),
                    only_due=False,
                )
        self.assertEqual(second[0]["status"], "failed_retryable")
        job = self._job(job_id)
        self.assertEqual(job["status"], "failed_retryable")
        self.assertEqual(job["next_run_at"], _after(65))
        self.assertGreater(job["next_run_at"], first_next)
        self.assertEqual(job["attempt_count"], 2)
        self.assertEqual(
            self.db.conn.execute(
                "SELECT COUNT(*) FROM audit_events WHERE job_id=?", (job_id,)
            ).fetchone()[0],
            audits_before + 1,
        )
        self.assertEqual(
            self.db.conn.execute(
                "SELECT COUNT(*) FROM job_events WHERE job_id=?", (job_id,)
            ).fetchone()[0],
            events_before + 1,
        )
        attempts = [
            (row["attempt_number"], row["status"], row["error_code"], row["error_summary"])
            for row in self.db.conn.execute(
                "SELECT attempt_number, status, error_code, error_summary FROM job_attempts "
                "WHERE job_id=? ORDER BY id",
                (job_id,),
            ).fetchall()
        ]
        self.assertEqual(
            attempts,
            [
                (1, "failed_retryable", "move_failed", "Could not roll back ingest move to inbox."),
                (2, "failed_retryable", "move_failed", "Could not roll back ingest move to inbox."),
            ],
        )
        self.assertTrue(destination.is_file())
        self.assertFalse(self.path.exists())

    def test_persistent_rollback_failure_exhausts_attempts_terminal_and_preserves_destination(self):
        self._register()
        job_id = self._issue_job(self.path)
        self.assertIsNotNone(
            job_runtime.claim_next_job(self.db, "worker-a", lease_seconds=60, now=STAMP)
        )
        self.db.conn.execute("UPDATE jobs SET max_attempts=2 WHERE id=?", (job_id,))
        destination = self.library / "Artist/2020 - Album/01 Song.flac"
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(self.path.read_bytes())
        self.path.unlink()
        logical = f"inbox/{self.path.name}"
        job_runtime.record_move_intent(
            self.db,
            job_id,
            "worker-a",
            {
                "step": "moving",
                "source": logical,
                "inbox_path": logical,
                "destination": "library/Artist/2020 - Album/01 Song.flac",
                "kind": "library",
                "outcome": "imported",
            },
            now=STAMP,
        )
        self.db.conn.commit()
        with mock.patch.object(job_runtime.random, "random", return_value=0.0):
            with mock.patch.object(
                watch_inbox, "safe_move", side_effect=OSError("disk full")
            ):
                first = watch_inbox.reconcile_ingest_moves(
                    self.db,
                    inbox_root=self.inbox,
                    library_root=self.library,
                    quarantine_root=self.quarantine,
                    now=STAMP,
                    only_due=False,
                )
                self.assertEqual(first[0]["status"], "failed_retryable")
                job = self._job(job_id)
                self.assertEqual((job["status"], job["attempt_count"]), ("failed_retryable", 1))
                self.assertEqual(job["next_run_at"], _after(30))

                second = watch_inbox.reconcile_ingest_moves(
                    self.db,
                    inbox_root=self.inbox,
                    library_root=self.library,
                    quarantine_root=self.quarantine,
                    now=_after(30),
                    only_due=True,
                )
        self.assertEqual(len(second), 1)
        self.assertEqual(second[0]["status"], "failed_terminal")
        self.assertEqual(second[0]["error_code"], "move_failed")
        job = self._job(job_id)
        self.assertEqual(job["status"], "failed_terminal")
        self.assertEqual((job["error_code"], job["attempt_count"]), ("move_failed", 2))
        self.assertIsNone(job["next_run_at"])
        self.assertEqual(job["finished_at"], _after(30))
        attempts = [
            (row["attempt_number"], row["status"], row["error_code"])
            for row in self.db.conn.execute(
                "SELECT attempt_number, status, error_code FROM job_attempts "
                "WHERE job_id=? ORDER BY id",
                (job_id,),
            ).fetchall()
        ]
        self.assertEqual(
            attempts,
            [
                (1, "failed_retryable", "move_failed"),
                (2, "failed_terminal", "move_failed"),
            ],
        )
        self.assertTrue(destination.is_file())
        self.assertEqual(destination.read_bytes(), b"audio-bytes")
        self.assertFalse(self.path.exists())
        with mock.patch.object(watch_inbox, "safe_move") as move:
            later = watch_inbox.reconcile_ingest_moves(
                self.db,
                inbox_root=self.inbox,
                library_root=self.library,
                quarantine_root=self.quarantine,
                now=_after(100),
                only_due=False,
            )
        self.assertEqual(later, [])
        move.assert_not_called()
        self.assertEqual(self._job(job_id)["status"], "failed_terminal")

    def test_quarantine_rollback_failure_keeps_reason_file_until_move_succeeds(self):
        self._register()
        bad_path = self.inbox / "Bad - Song.flac"
        bad_path.write_bytes(b"bad-audio-bytes")
        job_id = self._issue_job(bad_path)
        self.assertIsNotNone(
            job_runtime.claim_next_job(self.db, "worker-a", lease_seconds=60, now=STAMP)
        )
        destination = self.quarantine / "metadata_review" / bad_path.name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(b"bad-audio-bytes")
        reason_file = destination.with_name(destination.name + ".reason.json")
        reason_file.write_text(json.dumps({"reason": "metadata_review"}), encoding="utf-8")
        bad_path.unlink()
        logical = f"inbox/{bad_path.name}"
        job_runtime.record_move_intent(
            self.db,
            job_id,
            "worker-a",
            {
                "step": "moving",
                "source": logical,
                "inbox_path": logical,
                "destination": f"quarantine/metadata_review/{bad_path.name}",
                "kind": "quarantine",
                "reason": "metadata_review",
                "outcome": "metadata_review",
            },
            now=STAMP,
        )
        with mock.patch.object(
            watch_inbox, "safe_move", side_effect=OSError("disk full")
        ):
            failed = watch_inbox.reconcile_ingest_moves(
                self.db,
                inbox_root=self.inbox,
                library_root=self.library,
                quarantine_root=self.quarantine,
                now=STAMP,
                only_due=False,
            )
        self.assertEqual(failed[0]["status"], "failed_retryable")
        self.assertTrue(destination.is_file())
        self.assertTrue(reason_file.is_file())
        self.assertFalse(bad_path.exists())

        retried = watch_inbox.reconcile_ingest_moves(
            self.db,
            inbox_root=self.inbox,
            library_root=self.library,
            quarantine_root=self.quarantine,
            now=_after(5),
            only_due=False,
        )
        self.assertEqual(retried[0]["status"], "queued")
        self.assertEqual(retried[0]["action"], "rolled_back")
        self.assertTrue(bad_path.is_file())
        self.assertFalse(destination.exists())
        self.assertFalse(reason_file.exists())
        self.assertEqual(self._job(job_id)["status"], "queued")

    def test_heartbeat_thread_keeps_heartbeat_and_lease_fresh_and_loop_stops(self):
        self._patch("musicbrainz_lookup", return_value=[make_candidate()])
        self._patch("validate_audio", side_effect=lambda path: self.audio)
        original_process = watch_inbox.process_file
        observed = {}
        stop_event = threading.Event()

        def slow_process(path, db, duplicate_config=None, move_intent=None):
            initial_job = db.conn.execute(
                "SELECT lease_until FROM jobs WHERE type='ingest.process' ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
            initial_heartbeat = db.conn.execute(
                "SELECT * FROM worker_heartbeats WHERE worker_id='worker-a'"
            ).fetchone()
            observed["initial_lease"] = initial_job["lease_until"]
            observed["initial_heartbeat"] = (
                initial_heartbeat["heartbeat_at"] if initial_heartbeat else None
            )
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                time.sleep(0.05)
                row = db.conn.execute(
                    "SELECT * FROM worker_heartbeats WHERE worker_id='worker-a'"
                ).fetchone()
                job_row = db.conn.execute(
                    "SELECT lease_until FROM jobs WHERE type='ingest.process' "
                    "ORDER BY created_at DESC LIMIT 1"
                ).fetchone()
                if (
                    row
                    and initial_heartbeat
                    and row["heartbeat_at"] != initial_heartbeat["heartbeat_at"]
                    and job_row
                    and job_row["lease_until"] != initial_job["lease_until"]
                ):
                    observed["heartbeat"] = dict(row)
                    observed["lease"] = job_row["lease_until"]
                    break
            result = original_process(path, db, duplicate_config, move_intent=move_intent)
            stop_event.set()
            return result

        job_id = self._issue_job(self.path, now=job_runtime.now_iso())
        job_runtime.register_worker(self.db, "worker-a")
        heartbeat = job_runtime.HeartbeatThread(
            str(self.db.path), "worker-a", interval_seconds=0.05, lease_seconds=120
        )
        self.addCleanup(lambda: heartbeat.stop())
        heartbeat.start()
        with mock.patch.dict(os.environ, {"MUSIC_JOB_LEASE_SECONDS": "60"}), \
                mock.patch.object(watch_inbox, "process_file", side_effect=slow_process), \
                mock.patch.object(watch_inbox, "POLL_SECONDS", 0.05):
            watch_inbox.run_worker_loop(
                self.db,
                worker_id="worker-a",
                inbox_root=self.inbox,
                library_root=self.library,
                quarantine_root=self.quarantine,
                stop_event=stop_event,
                heartbeat=heartbeat,
            )
        self.assertTrue(stop_event.is_set())
        self.assertFalse(heartbeat.is_alive())
        self.assertIn("heartbeat", observed)
        self.assertIn("lease", observed)
        self.assertGreater(observed["lease"], observed["initial_lease"])
        self.assertNotEqual(observed["heartbeat"]["heartbeat_at"], observed["initial_heartbeat"])
        self.assertEqual(observed["heartbeat"]["status"], "running")
        self.assertEqual(observed["heartbeat"]["current_job_id"], job_id)
        self.assertEqual(observed["heartbeat"]["current_job_type"], "ingest.process")
        row = self.db.conn.execute(
            "SELECT * FROM worker_heartbeats WHERE worker_id='worker-a'"
        ).fetchone()
        self.assertEqual(row["status"], "stopped")
        self.assertIsNone(row["current_job_id"])
        self.assertEqual(row["last_success_job_id"], job_id)
        job = self._job(job_id)
        self.assertEqual(job["status"], "succeeded")
        self.assertTrue((self.library / "Artist/2020 - Album/01 Song.flac").is_file())


if __name__ == "__main__":
    unittest.main()
