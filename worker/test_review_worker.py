import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import job_runtime
import review_worker
from catalog_core import CatalogDB
from review_worker import (
    claim_review_job,
    process_review_job,
    reconcile_review_jobs,
)

STAMP = "2026-01-01T00:00:00+00:00"


def _after(seconds, base=STAMP):
    return (
        datetime.fromisoformat(base) + timedelta(seconds=seconds)
    ).isoformat(timespec="seconds")


class ReviewWorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.inbox = root / "inbox"
        self.quarantine = root / "quarantine"
        self.inbox.mkdir()
        (self.quarantine / "metadata_review").mkdir(parents=True)
        self.db = CatalogDB(root / "catalog.sqlite3")
        self.addCleanup(self.db.close)
        self.review_id = 1

    def seed_review(self, review_id=1, *, status="pending", revision=1, sha256="sha-1"):
        source = self.quarantine / "metadata_review" / f"song-{review_id}.mp3"
        source.write_bytes(b"audio-bytes")
        self.db.conn.execute(
            "INSERT INTO review_queue(id, inbox_path, quarantined_path, sha256, title, artist, album, "
            "reason, details_json, status, created_at, revision) VALUES("
            ":id, :inbox, :quarantined, :sha, 'Song', 'Artist', 'Album', 'metadata_review', '{}', :status, :created, :revision)",
            {
                "id": review_id,
                "inbox": f"inbox/song-{review_id}.mp3",
                "quarantined": str(source),
                "sha": sha256,
                "status": status,
                "created": STAMP,
                "revision": revision,
            },
        )
        self.db.conn.commit()
        return source

    def queue_job(self, job_id, action, *, review_id=None, revision=1, metadata=None, note=None):
        review_id = review_id or self.review_id
        payload = {"review_id": review_id, "action": action, "expected_revision": revision}
        if action == "approve":
            payload["metadata"] = metadata or {"artist": "Artist", "title": "Song", "album": "Album"}
        if action == "reject":
            payload["note"] = note or "not needed"
        self.db.conn.execute(
            "INSERT INTO jobs(id, type, status, payload_json, review_id, entity_type, entity_id, "
            "revision, created_at, updated_at) VALUES(:id, 'review.apply', 'queued', :payload, :review_id, "
            "'review', :entity, :revision, :created, :updated)",
            {
                "id": job_id,
                "payload": json.dumps(payload, ensure_ascii=False),
                "review_id": review_id,
                "entity": str(review_id),
                "revision": revision,
                "created": STAMP,
                "updated": STAMP,
            },
        )
        self.db.conn.commit()
        return payload

    def test_approve_moves_file_saves_override_audits_and_enqueues_ingest(self):
        source = self.seed_review()
        self.queue_job("job-approve", "approve", metadata={"artist": "Artist", "title": "Song", "album": "Album", "track": 3})
        job = claim_review_job(self.db, worker_id="worker-a")
        self.assertEqual(job["id"], "job-approve")
        result = process_review_job(self.db, "job-approve", worker_id="worker-a", inbox_dir=self.inbox, quarantine_dir=self.quarantine)
        self.assertEqual(result["status"], "succeeded")
        destination = self.inbox / source.name
        self.assertEqual(destination.read_bytes(), b"audio-bytes")
        self.assertFalse(source.exists())
        review = self.db.conn.execute("SELECT * FROM review_queue WHERE id=1").fetchone()
        self.assertEqual(review["status"], "queued")
        self.assertEqual(review["revision"], 2)
        self.assertIn("inbox/", review["resolution_note"])
        override = self.db.conn.execute("SELECT * FROM manual_overrides WHERE sha256='sha-1'").fetchone()
        self.assertEqual(json.loads(override["metadata_json"])["track"], 3)
        self.assertEqual(override["review_id"], 1)
        history = self.db.conn.execute("SELECT * FROM import_history ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(history["outcome"], "review_approved")
        self.assertEqual(history["review_id"], 1)
        job_row = self.db.conn.execute("SELECT * FROM jobs WHERE id='job-approve'").fetchone()
        self.assertEqual(job_row["status"], "succeeded")
        self.assertEqual(job_row["attempt_count"], 1)
        ingest = self.db.conn.execute("SELECT * FROM jobs WHERE type='ingest.process'").fetchone()
        self.assertEqual(ingest["status"], "queued")
        self.assertIn(destination.name, ingest["payload_json"])
        destination_stat = destination.stat()
        ingest_payload = json.loads(ingest["payload_json"])
        self.assertEqual(ingest["entity_type"], "inbox_file")
        self.assertEqual(
            ingest["entity_id"],
            f"inbox/{destination.name}|{destination_stat.st_size}|{destination_stat.st_mtime_ns}",
        )
        self.assertEqual(ingest["review_id"], 1)
        self.assertEqual(ingest_payload["inbox_path"], f"inbox/{destination.name}")
        self.assertEqual(ingest_payload["size"], destination_stat.st_size)
        self.assertEqual(ingest_payload["mtime_ns"], destination_stat.st_mtime_ns)
        self.assertEqual(ingest_payload["review_id"], 1)
        self.assertEqual(ingest_payload["source"], "review.apply")
        self.assertNotIn(str(self.tmp.name), ingest["payload_json"])
        self.assertNotIn(str(self.tmp.name), job_row["result_json"])
        for audit_row in self.db.conn.execute("SELECT safe_details_json FROM audit_events"):
            self.assertNotIn(str(self.tmp.name), audit_row["safe_details_json"])
        for history_row in self.db.conn.execute("SELECT inbox_path, quarantined_path FROM import_history"):
            self.assertFalse(str(history_row["inbox_path"]).startswith("/"))
            self.assertFalse(str(history_row["quarantined_path"]).startswith("/"))
        attempt = self.db.conn.execute("SELECT * FROM job_attempts WHERE job_id='job-approve'").fetchone()
        self.assertEqual(attempt["status"], "succeeded")
        events = [row["event"] for row in self.db.conn.execute("SELECT event FROM job_events WHERE job_id='job-approve' ORDER BY id")]
        self.assertEqual(events, ["claimed", "move_intent", "completed"])
        audit = self.db.conn.execute("SELECT * FROM audit_events ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(audit["action"], "review.approve")
        self.assertEqual(audit["actor_type"], "worker")
        self.assertEqual(audit["outcome"], "succeeded")

    def test_reject_closes_review_without_deleting_or_moving_file(self):
        source = self.seed_review()
        self.queue_job("job-reject", "reject", note="wrong version")
        claim_review_job(self.db, worker_id="worker-a")
        result = process_review_job(self.db, "job-reject", worker_id="worker-a", inbox_dir=self.inbox, quarantine_dir=self.quarantine)
        self.assertEqual(result["status"], "succeeded")
        self.assertTrue(source.is_file())
        self.assertEqual(list(self.inbox.iterdir()), [])
        review = self.db.conn.execute("SELECT * FROM review_queue WHERE id=1").fetchone()
        self.assertEqual(review["status"], "rejected")
        self.assertEqual(review["revision"], 2)
        self.assertEqual(review["resolution_note"], "wrong version")
        self.assertIsNotNone(review["resolved_at"])
        history = self.db.conn.execute("SELECT * FROM import_history ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(history["outcome"], "review_rejected")
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM jobs WHERE type='ingest.process'").fetchone()[0], 0)

    def test_requeue_removes_override_moves_file_and_enqueues_ingest(self):
        source = self.seed_review()
        self.db.save_override("sha-1", 1, {"artist": "Old", "title": "Old"})
        self.queue_job("job-requeue", "requeue")
        claim_review_job(self.db, worker_id="worker-a")
        result = process_review_job(self.db, "job-requeue", worker_id="worker-a", inbox_dir=self.inbox, quarantine_dir=self.quarantine)
        self.assertEqual(result["status"], "succeeded")
        self.assertTrue((self.inbox / source.name).is_file())
        self.assertFalse(source.exists())
        self.assertIsNone(self.db.get_override("sha-1"))
        review = self.db.conn.execute("SELECT * FROM review_queue WHERE id=1").fetchone()
        self.assertEqual((review["status"], review["revision"]), ("queued", 2))
        history = self.db.conn.execute("SELECT outcome FROM import_history ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(history["outcome"], "review_requeued_auto")
        ingest = self.db.conn.execute("SELECT * FROM jobs WHERE type='ingest.process'").fetchone()
        destination = self.inbox / source.name
        destination_stat = destination.stat()
        ingest_payload = json.loads(ingest["payload_json"])
        self.assertEqual(
            ingest["entity_id"],
            f"inbox/{destination.name}|{destination_stat.st_size}|{destination_stat.st_mtime_ns}",
        )
        self.assertEqual(ingest_payload["inbox_path"], f"inbox/{destination.name}")
        self.assertEqual(ingest_payload["size"], destination_stat.st_size)
        self.assertEqual(ingest_payload["mtime_ns"], destination_stat.st_mtime_ns)
        self.assertEqual(ingest_payload["source"], "review.apply")
        self.assertNotIn(str(self.tmp.name), ingest["payload_json"])

    def test_concurrent_claims_only_one_worker_gets_the_job(self):
        self.seed_review()
        self.queue_job("job-1", "approve")
        second_db = CatalogDB(Path(self.tmp.name) / "catalog.sqlite3")
        try:
            first = claim_review_job(self.db, worker_id="worker-a")
            second = claim_review_job(second_db, worker_id="worker-b")
        finally:
            second_db.close()
        self.assertIsNotNone(first)
        self.assertIsNone(second)
        job = self.db.conn.execute("SELECT status, worker_id, attempt_count FROM jobs WHERE id='job-1'").fetchone()
        self.assertEqual((job["status"], job["worker_id"], job["attempt_count"]), ("running", "worker-a", 1))
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM job_attempts WHERE job_id='job-1'").fetchone()[0], 1)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM job_events WHERE job_id='job-1' AND event='claimed'").fetchone()[0], 1)

    def test_duplicate_or_stale_job_fails_without_second_file_move(self):
        source = self.seed_review()
        self.queue_job("job-first", "approve")
        claim_review_job(self.db, worker_id="worker-a")
        first = process_review_job(self.db, "job-first", worker_id="worker-a", inbox_dir=self.inbox, quarantine_dir=self.quarantine)
        self.assertEqual(first["status"], "succeeded")
        self.queue_job("job-second", "approve", revision=1)
        claim_review_job(self.db, worker_id="worker-b")
        second = process_review_job(self.db, "job-second", worker_id="worker-b", inbox_dir=self.inbox, quarantine_dir=self.quarantine)
        self.assertEqual(second["status"], "failed_terminal")
        self.assertEqual(second["error_code"], "stale_revision")
        self.assertEqual(len(list(self.inbox.iterdir())), 1)
        self.assertFalse(source.exists())
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM import_history WHERE outcome='review_approved'").fetchone()[0], 1)
        job2 = self.db.conn.execute("SELECT status, error_code FROM jobs WHERE id='job-second'").fetchone()
        self.assertEqual((job2["status"], job2["error_code"]), ("failed_terminal", "stale_revision"))
        attempts = self.db.conn.execute("SELECT status FROM job_attempts WHERE job_id='job-second'").fetchone()
        self.assertEqual(attempts["status"], "failed_terminal")


    def test_same_basename_reviews_do_not_overwrite_each_other(self):
        first_source = self.seed_review(1, sha256="sha-1")
        second_dir = self.quarantine / "metadata_review"
        second_source = second_dir / "song-2.mp3"
        second_source.write_bytes(b"audio-two")
        self.db.conn.execute(
            "INSERT INTO review_queue(id, inbox_path, quarantined_path, sha256, title, artist, album, "
            "reason, details_json, status, created_at, revision) VALUES("
            "2, 'inbox/song-2.mp3', :quarantined, 'sha-2', 'Song', 'Artist', 'Album', 'metadata_review', '{}', "
            "'pending', :created, 1)",
            {"quarantined": str(second_source), "created": STAMP},
        )
        self.db.conn.commit()
        first_source = first_dir = self.quarantine / "first"
        first_dir.mkdir()
        first_source = first_dir / "same.mp3"
        first_source.write_bytes(b"audio-one")
        self.db.conn.execute("UPDATE review_queue SET quarantined_path=? WHERE id=1", (str(first_source),))
        self.db.conn.execute("UPDATE review_queue SET quarantined_path=? WHERE id=2", (str(second_source.with_name("same.mp3")),))
        second_source.with_name("same.mp3").write_bytes(b"audio-two")
        second_source.unlink()
        self.db.conn.commit()
        self.queue_job("job-a", "approve", review_id=1)
        self.queue_job("job-b", "approve", review_id=2)
        claim_review_job(self.db, worker_id="worker-a")
        first = process_review_job(self.db, "job-a", worker_id="worker-a", inbox_dir=self.inbox, quarantine_dir=self.quarantine)
        claim_review_job(self.db, worker_id="worker-b")
        second = process_review_job(self.db, "job-b", worker_id="worker-b", inbox_dir=self.inbox, quarantine_dir=self.quarantine)
        self.assertEqual(first["status"], "succeeded")
        self.assertEqual(second["status"], "succeeded")
        files = sorted(path.read_bytes() for path in self.inbox.iterdir())
        self.assertEqual(files, [b"audio-one", b"audio-two"])
        self.assertEqual(len(list(self.inbox.iterdir())), 2)

    def test_missing_file_marks_review_failed_and_errors_have_no_absolute_paths(self):
        source = self.seed_review()
        source.unlink()
        self.queue_job("job-missing", "approve")
        claim_review_job(self.db, worker_id="worker-a")
        result = process_review_job(self.db, "job-missing", worker_id="worker-a", inbox_dir=self.inbox, quarantine_dir=self.quarantine)
        self.assertEqual(result["status"], "failed_terminal")
        self.assertEqual(result["error_code"], "file_missing")
        review = self.db.conn.execute("SELECT status, revision FROM review_queue WHERE id=1").fetchone()
        self.assertEqual(review["status"], "failed")
        self.assertGreater(review["revision"], 1)
        history = self.db.conn.execute("SELECT outcome, quarantined_path FROM import_history ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(history["outcome"], "review_failed")
        self.assertFalse(str(history["quarantined_path"]).startswith("/"))
        job = self.db.conn.execute("SELECT error_summary FROM jobs WHERE id='job-missing'").fetchone()
        self.assertNotIn(str(self.quarantine), job["error_summary"])
        self.assertNotIn("/tmp", job["error_summary"])
        events = [row["event"] for row in self.db.conn.execute("SELECT event FROM job_events WHERE job_id='job-missing' ORDER BY id")]
        self.assertEqual(events, ["claimed", "failed"])
        audit = self.db.conn.execute("SELECT action, outcome FROM audit_events ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual((audit["action"], audit["outcome"]), ("review.approve", "failed"))

    def test_malformed_payload_fails_terminally_without_crashing_worker(self):
        self.seed_review()
        self.db.conn.execute(
            "INSERT INTO jobs(id, type, status, payload_json, review_id, entity_type, entity_id, "
            "created_at, updated_at) VALUES('job-bad', 'review.apply', 'queued', '{not json', 1, 'review', '1', ?, ?)",
            (STAMP, STAMP),
        )
        self.db.conn.commit()
        claim_review_job(self.db, worker_id="worker-a")
        result = process_review_job(self.db, "job-bad", worker_id="worker-a", inbox_dir=self.inbox, quarantine_dir=self.quarantine)
        self.assertEqual(result["status"], "failed_terminal")
        self.assertEqual(result["error_code"], "invalid_job_payload")
        job = self.db.conn.execute("SELECT status, error_code FROM jobs WHERE id='job-bad'").fetchone()
        self.assertEqual((job["status"], job["error_code"]), ("failed_terminal", "invalid_job_payload"))
        self.seed_review(2)
        self.queue_job("job-bad2", "approve", review_id=2)
        self.db.conn.execute("UPDATE jobs SET payload_json=? WHERE id='job-bad2'", (json.dumps({"review_id": 2, "action": "approve", "metadata": {"artist": "A", "title": "T"}}),))
        self.db.conn.commit()
        claim_review_job(self.db, worker_id="worker-b")
        result2 = process_review_job(self.db, "job-bad2", worker_id="worker-b", inbox_dir=self.inbox, quarantine_dir=self.quarantine)
        self.assertEqual(result2["status"], "failed_terminal")
        self.assertEqual(result2["error_code"], "invalid_job_payload")



    def test_reconcile_finalizes_job_after_crash_between_move_and_db_update(self):
        from review_worker import reconcile_review_jobs

        source = self.seed_review()
        self.queue_job("job-crash", "approve")
        claim_review_job(self.db, worker_id="worker-a")
        destination = self.inbox / source.name
        self.db.conn.execute(
            "UPDATE review_queue SET status='queued', revision=2, resolution_note='applying review decision' WHERE id=1"
        )
        intent = {"step": "moving", "review_id": 1, "action": "approve", "revision": 2, "destination": destination.name}
        self.db.conn.execute(
            "UPDATE jobs SET result_json=? WHERE id='job-crash'",
            (json.dumps(intent),),
        )
        self.db.conn.commit()
        source.replace(destination)
        results = reconcile_review_jobs(self.db, inbox_dir=self.inbox, quarantine_dir=self.quarantine)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["status"], "succeeded")
        job = self.db.conn.execute("SELECT status FROM jobs WHERE id='job-crash'").fetchone()
        self.assertEqual(job["status"], "succeeded")
        history = self.db.conn.execute("SELECT outcome FROM import_history ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(history["outcome"], "review_approved")
        self.assertIsNotNone(self.db.get_override("sha-1"))
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM jobs WHERE type='ingest.process'").fetchone()[0], 1)

    def test_reconcile_uses_fresh_destination_when_source_and_destination_both_exist(self):
        source = self.seed_review()
        self.queue_job("job-both", "approve")
        claim_review_job(self.db, worker_id="worker-a", now=STAMP)
        existing = self.inbox / source.name
        existing.write_bytes(b"unrelated-inbox-bytes")
        self.db.conn.execute(
            "UPDATE review_queue SET status='queued', revision=2, resolution_note='applying review decision' WHERE id=1"
        )
        intent = {
            "step": "moving",
            "review_id": 1,
            "action": "approve",
            "revision": 2,
            "destination": source.name,
        }
        self.db.conn.execute(
            "UPDATE jobs SET result_json=? WHERE id='job-both'",
            (json.dumps(intent),),
        )
        self.db.conn.commit()
        results = reconcile_review_jobs(
            self.db, inbox_dir=self.inbox, quarantine_dir=self.quarantine, now=STAMP
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["status"], "succeeded")
        self.assertEqual(existing.read_bytes(), b"unrelated-inbox-bytes")
        self.assertFalse(source.exists())
        moved = [path for path in self.inbox.iterdir() if path.name != source.name]
        self.assertEqual(len(moved), 1)
        self.assertEqual(moved[0].read_bytes(), b"audio-bytes")
        job = self.db.conn.execute("SELECT * FROM jobs WHERE id='job-both'").fetchone()
        self.assertEqual(job["status"], "succeeded")
        self.assertEqual(json.loads(job["result_json"])["inbox_path"], f"inbox/{moved[0].name}")
        ingest = self.db.conn.execute(
            "SELECT payload_json FROM jobs WHERE type='ingest.process'"
        ).fetchone()
        self.assertEqual(json.loads(ingest["payload_json"])["inbox_path"], f"inbox/{moved[0].name}")
        review = self.db.conn.execute("SELECT * FROM review_queue WHERE id=1").fetchone()
        self.assertEqual((review["status"], review["revision"]), ("queued", 2))
        self.assertIn(f"inbox/{moved[0].name}", review["resolution_note"])
        history = self.db.conn.execute(
            "SELECT inbox_path, outcome FROM import_history ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(history["outcome"], "review_approved")
        self.assertEqual(history["inbox_path"], f"inbox/{moved[0].name}")
        self.assertIsNotNone(self.db.get_override("sha-1"))

    def test_reconcile_invalid_intent_marks_review_failed_and_job_terminal(self):
        source = self.seed_review()
        self.queue_job("job-invalid-intent", "approve")
        claim_review_job(self.db, worker_id="worker-a", now=STAMP)
        self.db.conn.execute(
            "UPDATE review_queue SET status='queued', revision=2, resolution_note='applying review decision' WHERE id=1"
        )
        intent = {
            "step": "moving",
            "review_id": 1,
            "action": "approve",
            "revision": 2,
            "destination": "../escape.mp3",
        }
        self.db.conn.execute(
            "UPDATE jobs SET result_json=? WHERE id='job-invalid-intent'",
            (json.dumps(intent),),
        )
        self.db.conn.commit()
        results = reconcile_review_jobs(
            self.db, inbox_dir=self.inbox, quarantine_dir=self.quarantine, now=STAMP
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["status"], "failed_terminal")
        self.assertEqual(results[0]["error_code"], "invalid_job_payload")
        job = self.db.conn.execute(
            "SELECT status, error_code FROM jobs WHERE id='job-invalid-intent'"
        ).fetchone()
        self.assertEqual((job["status"], job["error_code"]), ("failed_terminal", "invalid_job_payload"))
        review = self.db.conn.execute("SELECT status, revision, resolution_note FROM review_queue WHERE id=1").fetchone()
        self.assertEqual((review["status"], review["revision"]), ("failed", 3))
        self.assertIn("invalid move intent", review["resolution_note"])
        history = self.db.conn.execute(
            "SELECT outcome, quarantined_path FROM import_history ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(history["outcome"], "review_failed")
        self.assertFalse(str(history["quarantined_path"]).startswith("/"))
        self.assertTrue(source.is_file())
        self.assertEqual(list(self.inbox.iterdir()), [])

    def test_unhashable_action_fails_terminally_in_process_and_reconcile(self):
        source = self.seed_review()
        self.queue_job("job-unhashable", "approve")
        self.db.conn.execute(
            "UPDATE jobs SET payload_json=? WHERE id='job-unhashable'",
            (
                json.dumps(
                    {
                        "review_id": 1,
                        "action": ["approve"],
                        "expected_revision": 1,
                        "metadata": {"artist": "Artist", "title": "Song"},
                    }
                ),
            ),
        )
        self.db.conn.commit()
        claim_review_job(self.db, worker_id="worker-a", now=STAMP)
        result = process_review_job(
            self.db,
            "job-unhashable",
            worker_id="worker-a",
            inbox_dir=self.inbox,
            quarantine_dir=self.quarantine,
            now=STAMP,
        )
        self.assertEqual(result["status"], "failed_terminal")
        self.assertEqual(result["error_code"], "invalid_job_payload")
        job = self.db.conn.execute(
            "SELECT status, error_code FROM jobs WHERE id='job-unhashable'"
        ).fetchone()
        self.assertEqual((job["status"], job["error_code"]), ("failed_terminal", "invalid_job_payload"))

        self.queue_job("job-unhashable-reconcile", "approve")
        claim_review_job(self.db, worker_id="worker-b", now=STAMP)
        self.db.conn.execute(
            "UPDATE jobs SET payload_json=? WHERE id='job-unhashable-reconcile'",
            (json.dumps({"review_id": 1, "action": {"approve": True}, "expected_revision": 1}),),
        )
        self.db.conn.execute(
            "UPDATE jobs SET result_json=? WHERE id='job-unhashable-reconcile'",
            (
                json.dumps(
                    {
                        "step": "moving",
                        "review_id": 1,
                        "action": {"approve": True},
                        "revision": 2,
                        "destination": source.name,
                    }
                ),
            ),
        )
        self.db.conn.execute(
            "UPDATE review_queue SET status='queued', revision=2, resolution_note='applying review decision' WHERE id=1"
        )
        self.db.conn.commit()
        results = reconcile_review_jobs(
            self.db, inbox_dir=self.inbox, quarantine_dir=self.quarantine, now=STAMP
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["status"], "failed_terminal")
        self.assertEqual(results[0]["error_code"], "invalid_job_payload")
        job = self.db.conn.execute(
            "SELECT status, error_code FROM jobs WHERE id='job-unhashable-reconcile'"
        ).fetchone()
        self.assertEqual((job["status"], job["error_code"]), ("failed_terminal", "invalid_job_payload"))
        self.assertTrue(source.is_file())
        self.assertEqual(list(self.inbox.iterdir()), [])

    def test_failed_history_inbox_path_is_logical_and_missing_sha_is_computed_before_move(self):
        import hashlib

        self.seed_review(sha256="")
        self.db.conn.execute("UPDATE review_queue SET inbox_path=? WHERE id=1", ("/home/secret/inbox/song-1.mp3",))
        self.db.conn.commit()
        self.queue_job("job-sha", "approve")
        claim_review_job(self.db, worker_id="worker-a")
        result = process_review_job(self.db, "job-sha", worker_id="worker-a", inbox_dir=self.inbox, quarantine_dir=self.quarantine)
        self.assertEqual(result["status"], "succeeded")
        expected = hashlib.sha256(b"audio-bytes").hexdigest()
        override = self.db.conn.execute("SELECT sha256 FROM manual_overrides").fetchone()
        self.assertEqual(override["sha256"], expected)
        history = self.db.conn.execute("SELECT inbox_path, sha256 FROM import_history ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(history["inbox_path"], "inbox/song-1.mp3")
        self.assertEqual(history["sha256"], expected)

        source2 = self.seed_review(2, sha256="sha-2")
        source2.unlink()
        self.db.conn.execute("UPDATE review_queue SET inbox_path=? WHERE id=2", ("/home/secret/inbox/song-2.mp3",))
        self.db.conn.commit()
        self.queue_job("job-fail", "approve", review_id=2)
        claim_review_job(self.db, worker_id="worker-b")
        process_review_job(self.db, "job-fail", worker_id="worker-b", inbox_dir=self.inbox, quarantine_dir=self.quarantine)
        failed_history = self.db.conn.execute("SELECT inbox_path FROM import_history WHERE outcome='review_failed'").fetchone()
        self.assertEqual(failed_history["inbox_path"], "inbox/song-2.mp3")

    def test_reserved_destination_from_running_job_prevents_same_basename_collision(self):
        self.seed_review(1)
        self.seed_review(2)
        first_dir = self.quarantine / "first"
        second_dir = self.quarantine / "second"
        first_dir.mkdir()
        second_dir.mkdir()
        first_source = first_dir / "same.mp3"
        second_source = second_dir / "same.mp3"
        first_source.write_bytes(b"audio-one")
        second_source.write_bytes(b"audio-two")
        self.db.conn.execute("UPDATE review_queue SET quarantined_path=? WHERE id=1", (str(first_source),))
        self.db.conn.execute("UPDATE review_queue SET quarantined_path=? WHERE id=2", (str(second_source),))
        self.db.conn.commit()
        self.queue_job("job-a", "approve", review_id=1)
        self.queue_job("job-b", "approve", review_id=2)
        claim_review_job(self.db, worker_id="worker-a")
        claim_review_job(self.db, worker_id="worker-b")
        self.db.conn.execute("UPDATE review_queue SET status='queued', revision=2 WHERE id=1")
        self.db.conn.execute(
            "UPDATE jobs SET result_json=? WHERE id='job-a'",
            (json.dumps({"step": "moving", "destination": "same.mp3", "review_id": 1, "action": "approve", "revision": 2}),),
        )
        self.db.conn.commit()
        result = process_review_job(self.db, "job-b", worker_id="worker-b", inbox_dir=self.inbox, quarantine_dir=self.quarantine)
        self.assertEqual(result["status"], "succeeded")
        moved_names = [path.name for path in self.inbox.iterdir()]
        self.assertEqual(len(moved_names), 1)
        self.assertNotEqual(moved_names[0], "same.mp3")
        first_source.rename(self.inbox / "same.mp3")
        self.assertEqual(sorted(path.read_bytes() for path in self.inbox.iterdir()), [b"audio-one", b"audio-two"])

    def test_apply_failed_schedules_retryable_without_changing_review_and_due_retry_applies_once(self):
        source = self.seed_review()
        self.queue_job("job-apply-fail", "approve")
        claimed = claim_review_job(self.db, worker_id="worker-a", now=STAMP)
        self.assertEqual(claimed["id"], "job-apply-fail")
        self.db.conn.execute(
            "CREATE TRIGGER fail_review_update BEFORE UPDATE ON review_queue "
            "BEGIN SELECT RAISE(ABORT, 'simulated failure'); END"
        )
        self.db.conn.commit()
        with mock.patch.object(job_runtime.random, "random", return_value=0.0):
            result = process_review_job(
                self.db,
                "job-apply-fail",
                worker_id="worker-a",
                inbox_dir=self.inbox,
                quarantine_dir=self.quarantine,
                now=STAMP,
            )
        self.assertEqual(result["status"], "failed_retryable")
        self.assertEqual(result["error_code"], "apply_failed")
        self.assertEqual(result["next_run_at"], _after(5))
        job = self.db.conn.execute("SELECT * FROM jobs WHERE id='job-apply-fail'").fetchone()
        self.assertEqual((job["status"], job["error_code"]), ("failed_retryable", "apply_failed"))
        self.assertEqual(job["attempt_count"], 1)
        self.assertEqual(job["next_run_at"], _after(5))
        self.assertIsNone(job["lease_until"])
        self.assertIsNone(job["result_json"])
        review = self.db.conn.execute("SELECT * FROM review_queue WHERE id=1").fetchone()
        self.assertEqual((review["status"], review["revision"]), ("pending", 1))
        self.assertTrue(source.is_file())
        self.assertEqual(list(self.inbox.iterdir()), [])
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM import_history").fetchone()[0], 0)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM manual_overrides").fetchone()[0], 0)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM jobs WHERE type='ingest.process'").fetchone()[0], 0)
        events = [row["event"] for row in self.db.conn.execute("SELECT event FROM job_events WHERE job_id='job-apply-fail' ORDER BY id")]
        self.assertEqual(events, ["claimed", "retry_scheduled"])
        attempt = self.db.conn.execute("SELECT * FROM job_attempts WHERE job_id='job-apply-fail'").fetchone()
        self.assertEqual((attempt["status"], attempt["error_code"]), ("failed_retryable", "apply_failed"))

        self.db.conn.execute("DROP TRIGGER fail_review_update")
        self.db.conn.commit()
        self.assertEqual(job_runtime.promote_due_jobs(self.db, now=_after(4)), [])
        self.assertIsNone(claim_review_job(self.db, worker_id="worker-b", now=_after(4)))
        self.assertEqual(job_runtime.promote_due_jobs(self.db, now=_after(5)), ["job-apply-fail"])
        claimed_again = claim_review_job(self.db, worker_id="worker-b", now=_after(5))
        self.assertEqual(claimed_again["id"], "job-apply-fail")
        retry = process_review_job(
            self.db,
            "job-apply-fail",
            worker_id="worker-b",
            inbox_dir=self.inbox,
            quarantine_dir=self.quarantine,
            now=_after(5),
        )
        self.assertEqual(retry["status"], "succeeded")
        destination = self.inbox / source.name
        self.assertTrue(destination.is_file())
        self.assertFalse(source.exists())
        review = self.db.conn.execute("SELECT status, revision FROM review_queue WHERE id=1").fetchone()
        self.assertEqual((review["status"], review["revision"]), ("queued", 2))
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM import_history WHERE outcome='review_approved'").fetchone()[0], 1)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM jobs WHERE type='ingest.process'").fetchone()[0], 1)
        self.assertIsNotNone(self.db.get_override("sha-1"))
        job = self.db.conn.execute("SELECT status, attempt_count FROM jobs WHERE id='job-apply-fail'").fetchone()
        self.assertEqual((job["status"], job["attempt_count"]), ("succeeded", 2))

    def test_reconcile_required_schedules_retryable_keeping_intent_then_reconciles_once(self):
        source = self.seed_review()
        self.queue_job("job-reconcile", "approve")
        claim_review_job(self.db, worker_id="worker-a", now=STAMP)
        with mock.patch.object(job_runtime.random, "random", return_value=0.0), \
                mock.patch.object(review_worker, "insert_ingest_job", side_effect=RuntimeError("boom")):
            result = process_review_job(
                self.db,
                "job-reconcile",
                worker_id="worker-a",
                inbox_dir=self.inbox,
                quarantine_dir=self.quarantine,
                now=STAMP,
            )
        self.assertEqual(result["status"], "failed_retryable")
        self.assertEqual(result["error_code"], "reconcile_required")
        self.assertEqual(result["next_run_at"], _after(5))
        destination = self.inbox / source.name
        self.assertTrue(destination.is_file())
        self.assertFalse(source.exists())
        job = self.db.conn.execute("SELECT * FROM jobs WHERE id='job-reconcile'").fetchone()
        self.assertEqual((job["status"], job["error_code"]), ("failed_retryable", "reconcile_required"))
        intent = json.loads(job["result_json"])
        self.assertEqual(intent["step"], "moving")
        self.assertEqual(intent["destination"], destination.name)
        review = self.db.conn.execute("SELECT status, revision FROM review_queue WHERE id=1").fetchone()
        self.assertEqual((review["status"], review["revision"]), ("queued", 2))
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM import_history").fetchone()[0], 0)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM jobs WHERE type='ingest.process'").fetchone()[0], 0)
        self.assertIsNone(self.db.get_override("sha-1"))

        self.assertEqual(
            reconcile_review_jobs(
                self.db,
                inbox_dir=self.inbox,
                quarantine_dir=self.quarantine,
                now=_after(4),
                only_due=True,
            ),
            [],
        )
        with mock.patch.object(review_worker, "safe_move") as move:
            results = reconcile_review_jobs(
                self.db,
                inbox_dir=self.inbox,
                quarantine_dir=self.quarantine,
                now=_after(5),
                only_due=True,
            )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["status"], "succeeded")
        move.assert_not_called()
        job = self.db.conn.execute("SELECT * FROM jobs WHERE id='job-reconcile'").fetchone()
        self.assertEqual(job["status"], "succeeded")
        saved = json.loads(job["result_json"])
        self.assertNotIn("step", saved)
        self.assertEqual(saved["status"], "queued")
        self.assertEqual(saved["action"], "approve")
        self.assertEqual(saved["inbox_path"], f"inbox/{destination.name}")
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM import_history WHERE outcome='review_approved'").fetchone()[0], 1)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM jobs WHERE type='ingest.process'").fetchone()[0], 1)
        self.assertIsNotNone(self.db.get_override("sha-1"))
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM job_events WHERE job_id='job-reconcile' AND event='completed'").fetchone()[0],
            1,
        )
        self.assertEqual(
            reconcile_review_jobs(
                self.db,
                inbox_dir=self.inbox,
                quarantine_dir=self.quarantine,
                now=_after(10),
                only_due=True,
            ),
            [],
        )
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM import_history").fetchone()[0], 1)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM jobs WHERE type='ingest.process'").fetchone()[0], 1)
        self.assertEqual(self.db.conn.execute("SELECT outcome FROM import_history").fetchone()[0], "review_approved")

    def test_move_failure_schedules_retryable_and_due_reconcile_completes_move(self):
        source = self.seed_review()
        self.queue_job("job-move-fail", "approve")
        claim_review_job(self.db, worker_id="worker-a", now=STAMP)
        real_move = review_worker.safe_move
        with mock.patch.object(job_runtime.random, "random", return_value=0.0), \
                mock.patch.object(review_worker, "safe_move", side_effect=OSError("denied")):
            result = process_review_job(
                self.db,
                "job-move-fail",
                worker_id="worker-a",
                inbox_dir=self.inbox,
                quarantine_dir=self.quarantine,
                now=STAMP,
            )
        self.assertEqual(result["status"], "failed_retryable")
        self.assertEqual(result["error_code"], "move_failed")
        self.assertEqual(result["next_run_at"], _after(5))
        destination = self.inbox / source.name
        self.assertTrue(source.is_file())
        self.assertFalse(destination.exists())
        job = self.db.conn.execute("SELECT * FROM jobs WHERE id='job-move-fail'").fetchone()
        self.assertEqual((job["status"], job["error_code"]), ("failed_retryable", "move_failed"))
        self.assertEqual(json.loads(job["result_json"])["step"], "moving")
        review = self.db.conn.execute("SELECT * FROM review_queue WHERE id=1").fetchone()
        self.assertEqual((review["status"], review["revision"]), ("queued", 2))
        self.assertEqual(review["resolution_note"], "applying review decision")
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM import_history").fetchone()[0], 0)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM jobs WHERE type='ingest.process'").fetchone()[0], 0)
        attempt = self.db.conn.execute("SELECT * FROM job_attempts WHERE job_id='job-move-fail'").fetchone()
        self.assertEqual((attempt["status"], attempt["error_code"]), ("failed_retryable", "move_failed"))

        self.assertEqual(
            reconcile_review_jobs(
                self.db,
                inbox_dir=self.inbox,
                quarantine_dir=self.quarantine,
                now=_after(4),
                only_due=True,
            ),
            [],
        )
        with mock.patch.object(review_worker, "safe_move", wraps=real_move) as move:
            results = reconcile_review_jobs(
                self.db,
                inbox_dir=self.inbox,
                quarantine_dir=self.quarantine,
                now=_after(5),
                only_due=True,
            )
        self.assertEqual(move.call_count, 1)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["status"], "succeeded")
        self.assertTrue(destination.is_file())
        self.assertFalse(source.exists())
        job = self.db.conn.execute("SELECT * FROM jobs WHERE id='job-move-fail'").fetchone()
        self.assertEqual(job["status"], "succeeded")
        review = self.db.conn.execute("SELECT * FROM review_queue WHERE id=1").fetchone()
        self.assertEqual((review["status"], review["revision"]), ("queued", 2))
        self.assertIn(f"inbox/{destination.name}", review["resolution_note"])
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM import_history").fetchone()[0], 1)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM jobs WHERE type='ingest.process'").fetchone()[0], 1)
        self.assertIsNotNone(self.db.get_override("sha-1"))

    def test_move_failure_exhausted_attempts_marks_review_failed_and_job_terminal(self):
        source = self.seed_review()
        self.queue_job("job-move-exhausted", "approve")
        claim_review_job(self.db, worker_id="worker-a", now=STAMP)
        with mock.patch.object(job_runtime.random, "random", return_value=0.0), \
                mock.patch.object(review_worker, "safe_move", side_effect=OSError("denied")):
            first = process_review_job(
                self.db,
                "job-move-exhausted",
                worker_id="worker-a",
                inbox_dir=self.inbox,
                quarantine_dir=self.quarantine,
                now=STAMP,
            )
        self.assertEqual(first["status"], "failed_retryable")
        self.assertTrue(source.is_file())
        self.assertFalse((self.inbox / source.name).exists())
        self.db.conn.execute("UPDATE jobs SET max_attempts=1 WHERE id='job-move-exhausted'")
        self.db.conn.commit()
        with mock.patch.object(review_worker, "safe_move", side_effect=OSError("denied")):
            results = reconcile_review_jobs(
                self.db,
                inbox_dir=self.inbox,
                quarantine_dir=self.quarantine,
                now=_after(5),
                only_due=True,
            )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["status"], "failed_terminal")
        self.assertEqual(results[0]["error_code"], "move_failed")
        self.assertTrue(source.is_file())
        self.assertFalse((self.inbox / source.name).exists())
        job = self.db.conn.execute("SELECT * FROM jobs WHERE id='job-move-exhausted'").fetchone()
        self.assertEqual((job["status"], job["error_code"]), ("failed_terminal", "move_failed"))
        self.assertIsNotNone(job["finished_at"])
        review = self.db.conn.execute("SELECT * FROM review_queue WHERE id=1").fetchone()
        self.assertEqual(review["status"], "failed")
        self.assertEqual(review["revision"], 3)
        self.assertIn("move_failed", self.db.conn.execute("SELECT note FROM import_history ORDER BY id DESC LIMIT 1").fetchone()["note"])
        history = self.db.conn.execute("SELECT * FROM import_history ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(history["outcome"], "review_failed")
        self.assertFalse(str(history["quarantined_path"]).startswith("/"))
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM jobs WHERE type='ingest.process'").fetchone()[0], 0)
        self.assertIsNone(self.db.get_override("sha-1"))
        attempt = self.db.conn.execute("SELECT * FROM job_attempts WHERE job_id='job-move-exhausted' ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual((attempt["status"], attempt["error_code"]), ("failed_terminal", "move_failed"))

    def test_reconcile_failures_increment_attempts_and_exhaust_after_max_attempts(self):
        source = self.seed_review()
        self.queue_job("job-reconcile-exhaust", "approve")
        claim_review_job(self.db, worker_id="worker-a", now=STAMP)
        with mock.patch.object(job_runtime.random, "random", return_value=0.0), \
                mock.patch.object(review_worker, "safe_move", side_effect=OSError("denied")):
            first = process_review_job(
                self.db,
                "job-reconcile-exhaust",
                worker_id="worker-a",
                inbox_dir=self.inbox,
                quarantine_dir=self.quarantine,
                now=STAMP,
            )
        self.assertEqual(first["status"], "failed_retryable")
        self.assertEqual(first["next_run_at"], _after(5))
        job = self.db.conn.execute("SELECT * FROM jobs WHERE id='job-reconcile-exhaust'").fetchone()
        self.assertEqual(job["attempt_count"], 1)

        with mock.patch.object(job_runtime.random, "random", return_value=0.0), \
                mock.patch.object(review_worker, "safe_move", side_effect=OSError("denied")):
            second = reconcile_review_jobs(
                self.db,
                inbox_dir=self.inbox,
                quarantine_dir=self.quarantine,
                now=_after(5),
                only_due=True,
            )
        self.assertEqual(len(second), 1)
        self.assertEqual(second[0]["status"], "failed_retryable")
        self.assertEqual(second[0]["error_code"], "move_failed")
        self.assertEqual(second[0]["next_run_at"], _after(15))
        job = self.db.conn.execute("SELECT * FROM jobs WHERE id='job-reconcile-exhaust'").fetchone()
        self.assertEqual((job["status"], job["attempt_count"]), ("failed_retryable", 2))
        self.assertEqual(job["next_run_at"], _after(15))
        self.assertEqual(json.loads(job["result_json"])["step"], "moving")
        review = self.db.conn.execute("SELECT status, revision FROM review_queue WHERE id=1").fetchone()
        self.assertEqual((review["status"], review["revision"]), ("queued", 2))
        self.assertTrue(source.is_file())
        self.assertFalse((self.inbox / source.name).exists())
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM import_history").fetchone()[0], 0)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM jobs WHERE type='ingest.process'").fetchone()[0], 0)
        attempts = [
            (row["attempt_number"], row["status"], row["error_code"])
            for row in self.db.conn.execute(
                "SELECT attempt_number, status, error_code FROM job_attempts "
                "WHERE job_id='job-reconcile-exhaust' ORDER BY id"
            )
        ]
        self.assertEqual(
            attempts,
            [
                (1, "failed_retryable", "move_failed"),
                (2, "failed_retryable", "move_failed"),
            ],
        )

        with mock.patch.object(review_worker, "safe_move") as move:
            self.assertEqual(
                reconcile_review_jobs(
                    self.db,
                    inbox_dir=self.inbox,
                    quarantine_dir=self.quarantine,
                    now=_after(14),
                    only_due=True,
                ),
                [],
            )
        move.assert_not_called()

        with mock.patch.object(review_worker, "safe_move", side_effect=OSError("denied")):
            third = reconcile_review_jobs(
                self.db,
                inbox_dir=self.inbox,
                quarantine_dir=self.quarantine,
                now=_after(15),
                only_due=True,
            )
        self.assertEqual(len(third), 1)
        self.assertEqual(third[0]["status"], "failed_terminal")
        self.assertEqual(third[0]["error_code"], "move_failed")
        job = self.db.conn.execute("SELECT * FROM jobs WHERE id='job-reconcile-exhaust'").fetchone()
        self.assertEqual((job["status"], job["attempt_count"]), ("failed_terminal", 3))
        self.assertEqual(job["error_code"], "move_failed")
        self.assertIsNone(job["next_run_at"])
        self.assertEqual(job["finished_at"], _after(15))
        self.assertIsNone(job["result_json"])
        review = self.db.conn.execute("SELECT status, revision FROM review_queue WHERE id=1").fetchone()
        self.assertEqual((review["status"], review["revision"]), ("failed", 3))
        history = self.db.conn.execute("SELECT outcome FROM import_history ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(history["outcome"], "review_failed")
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM import_history").fetchone()[0], 1)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM jobs WHERE type='ingest.process'").fetchone()[0], 0)
        self.assertIsNone(self.db.get_override("sha-1"))
        self.assertTrue(source.is_file())
        self.assertFalse((self.inbox / source.name).exists())
        attempts = [
            (row["attempt_number"], row["status"], row["error_code"])
            for row in self.db.conn.execute(
                "SELECT attempt_number, status, error_code FROM job_attempts "
                "WHERE job_id='job-reconcile-exhaust' ORDER BY id"
            )
        ]
        self.assertEqual(
            attempts,
            [
                (1, "failed_retryable", "move_failed"),
                (2, "failed_retryable", "move_failed"),
                (3, "failed_terminal", "move_failed"),
            ],
        )
        events = [
            (row["event"], row["from_status"], row["to_status"])
            for row in self.db.conn.execute(
                "SELECT event, from_status, to_status FROM job_events "
                "WHERE job_id='job-reconcile-exhaust' ORDER BY id"
            )
        ]
        self.assertEqual(
            events,
            [
                ("claimed", "queued", "running"),
                ("move_intent", "running", "running"),
                ("retry_scheduled", "running", "failed_retryable"),
                ("retry_scheduled", "failed_retryable", "failed_retryable"),
                ("failed", "failed_retryable", "failed_terminal"),
            ],
        )
        audit = self.db.conn.execute("SELECT * FROM audit_events ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual((audit["action"], audit["outcome"]), ("review.approve", "failed"))
        self.assertEqual(json.loads(audit["safe_details_json"])["attempt_count"], 3)
        self.assertEqual(
            reconcile_review_jobs(
                self.db,
                inbox_dir=self.inbox,
                quarantine_dir=self.quarantine,
                now=_after(100),
                only_due=True,
            ),
            [],
        )
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM import_history").fetchone()[0], 1)

    def test_move_failure_on_last_attempt_marks_review_failed_terminal(self):
        source = self.seed_review()
        self.queue_job("job-move-last", "approve")
        claim_review_job(self.db, worker_id="worker-a", now=STAMP)
        self.db.conn.execute("UPDATE jobs SET max_attempts=1 WHERE id='job-move-last'")
        self.db.conn.commit()
        with mock.patch.object(review_worker, "safe_move", side_effect=OSError("denied")):
            result = process_review_job(
                self.db,
                "job-move-last",
                worker_id="worker-a",
                inbox_dir=self.inbox,
                quarantine_dir=self.quarantine,
                now=STAMP,
            )
        self.assertEqual(result["status"], "failed_terminal")
        self.assertEqual(result["error_code"], "move_failed")
        self.assertTrue(source.is_file())
        self.assertFalse((self.inbox / source.name).exists())
        job = self.db.conn.execute("SELECT * FROM jobs WHERE id='job-move-last'").fetchone()
        self.assertEqual((job["status"], job["error_code"]), ("failed_terminal", "move_failed"))
        review = self.db.conn.execute("SELECT status, revision FROM review_queue WHERE id=1").fetchone()
        self.assertEqual((review["status"], review["revision"]), ("failed", 3))
        history = self.db.conn.execute("SELECT outcome FROM import_history ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(history["outcome"], "review_failed")
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM jobs WHERE type='ingest.process'").fetchone()[0], 0)

    def test_terminal_review_conflicts_do_not_retry(self):
        source = self.seed_review(status="resolved")
        self.queue_job("job-state-conflict", "approve")
        claim_review_job(self.db, worker_id="worker-a", now=STAMP)
        conflict = process_review_job(
            self.db,
            "job-state-conflict",
            worker_id="worker-a",
            inbox_dir=self.inbox,
            quarantine_dir=self.quarantine,
            now=STAMP,
        )
        self.assertEqual(conflict["status"], "failed_terminal")
        self.assertEqual(conflict["error_code"], "review_state_conflict")
        job = self.db.conn.execute("SELECT status, error_code, next_run_at FROM jobs WHERE id='job-state-conflict'").fetchone()
        self.assertEqual((job["status"], job["error_code"], job["next_run_at"]), ("failed_terminal", "review_state_conflict", None))
        events = [row["event"] for row in self.db.conn.execute("SELECT event FROM job_events WHERE job_id='job-state-conflict' ORDER BY id")]
        self.assertEqual(events, ["claimed", "failed"])
        self.assertTrue(source.is_file())

        payload = {
            "review_id": 99,
            "action": "approve",
            "expected_revision": 1,
            "metadata": {"artist": "Artist", "title": "Song"},
        }
        self.db.conn.execute(
            "INSERT INTO jobs(id, type, status, payload_json, review_id, entity_type, entity_id, "
            "created_at, updated_at) VALUES('job-no-review', 'review.apply', 'queued', ?, NULL, 'review', '99', ?, ?)",
            (json.dumps(payload), STAMP, STAMP),
        )
        self.db.conn.commit()
        claim_review_job(self.db, worker_id="worker-b", now=STAMP)
        missing = process_review_job(
            self.db,
            "job-no-review",
            worker_id="worker-b",
            inbox_dir=self.inbox,
            quarantine_dir=self.quarantine,
            now=STAMP,
        )
        self.assertEqual(missing["status"], "failed_terminal")
        self.assertEqual(missing["error_code"], "review_not_found")
        job = self.db.conn.execute("SELECT status, error_code FROM jobs WHERE id='job-no-review'").fetchone()
        self.assertEqual((job["status"], job["error_code"]), ("failed_terminal", "review_not_found"))
        events = [row["event"] for row in self.db.conn.execute("SELECT event FROM job_events WHERE job_id='job-no-review' ORDER BY id")]
        self.assertEqual(events, ["claimed", "failed"])

    def test_expired_job_with_move_intent_reconciles_once(self):
        source = self.seed_review()
        self.queue_job("job-lease-intent", "approve")
        claim_review_job(self.db, worker_id="worker-a", lease_seconds=30, now=STAMP)
        destination = self.inbox / source.name
        self.db.conn.execute(
            "UPDATE review_queue SET status='queued', revision=2, resolution_note='applying review decision' WHERE id=1"
        )
        intent = {
            "step": "moving",
            "review_id": 1,
            "action": "approve",
            "revision": 2,
            "destination": destination.name,
            "digest": "sha-1",
        }
        self.db.conn.execute(
            "UPDATE jobs SET result_json=? WHERE id='job-lease-intent'",
            (json.dumps(intent),),
        )
        self.db.conn.commit()
        source.replace(destination)
        self.assertEqual(job_runtime.recover_expired_jobs(self.db, now=_after(31)), [])
        self.assertEqual(
            reconcile_review_jobs(
                self.db,
                inbox_dir=self.inbox,
                quarantine_dir=self.quarantine,
                now=_after(29),
                only_due=True,
            ),
            [],
        )
        job = self.db.conn.execute("SELECT status FROM jobs WHERE id='job-lease-intent'").fetchone()
        self.assertEqual(job["status"], "running")
        with mock.patch.object(review_worker, "safe_move") as move:
            results = reconcile_review_jobs(
                self.db,
                inbox_dir=self.inbox,
                quarantine_dir=self.quarantine,
                now=_after(31),
                only_due=True,
            )
        move.assert_not_called()
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["status"], "succeeded")
        job = self.db.conn.execute("SELECT * FROM jobs WHERE id='job-lease-intent'").fetchone()
        self.assertEqual(job["status"], "succeeded")
        self.assertIsNone(job["lease_until"])
        saved = json.loads(job["result_json"])
        self.assertNotIn("step", saved)
        self.assertEqual(saved["inbox_path"], f"inbox/{destination.name}")
        review = self.db.conn.execute("SELECT status, revision FROM review_queue WHERE id=1").fetchone()
        self.assertEqual((review["status"], review["revision"]), ("queued", 2))
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM import_history").fetchone()[0], 1)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM jobs WHERE type='ingest.process'").fetchone()[0], 1)
        self.assertIsNotNone(self.db.get_override("sha-1"))
        attempt = self.db.conn.execute("SELECT status FROM job_attempts WHERE job_id='job-lease-intent'").fetchone()
        self.assertEqual(attempt["status"], "succeeded")
        self.assertEqual(
            reconcile_review_jobs(
                self.db,
                inbox_dir=self.inbox,
                quarantine_dir=self.quarantine,
                now=_after(40),
                only_due=True,
            ),
            [],
        )
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM import_history").fetchone()[0], 1)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM jobs WHERE type='ingest.process'").fetchone()[0], 1)
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM job_events WHERE job_id='job-lease-intent' AND event='completed'").fetchone()[0],
            1,
        )

    def test_expired_review_job_without_intent_retries_with_persisted_attempt_count(self):
        source = self.seed_review()
        self.queue_job("job-lease-retry", "approve")
        claim_review_job(self.db, worker_id="worker-a", lease_seconds=30, now=STAMP)
        self.assertEqual(
            reconcile_review_jobs(
                self.db,
                inbox_dir=self.inbox,
                quarantine_dir=self.quarantine,
                now=_after(31),
                only_due=True,
            ),
            [],
        )
        with mock.patch.object(job_runtime.random, "random", return_value=0.0):
            recovered = job_runtime.recover_expired_jobs(self.db, now=_after(31))
        self.assertEqual(len(recovered), 1)
        self.assertEqual(recovered[0]["status"], "failed_retryable")
        self.assertEqual(recovered[0]["error_code"], "lease_expired")
        self.assertEqual(recovered[0]["next_run_at"], _after(36))
        job = self.db.conn.execute("SELECT * FROM jobs WHERE id='job-lease-retry'").fetchone()
        self.assertEqual((job["status"], job["error_code"]), ("failed_retryable", "lease_expired"))
        self.assertEqual(job["attempt_count"], 1)
        self.assertEqual(job["next_run_at"], _after(36))
        self.assertIsNone(job["lease_until"])
        self.assertIsNone(job["result_json"])
        first_attempt = self.db.conn.execute(
            "SELECT * FROM job_attempts WHERE job_id='job-lease-retry' ORDER BY id LIMIT 1"
        ).fetchone()
        self.assertEqual(
            (first_attempt["attempt_number"], first_attempt["status"], first_attempt["error_code"]),
            (1, "interrupted", "lease_expired"),
        )
        review = self.db.conn.execute("SELECT status, revision FROM review_queue WHERE id=1").fetchone()
        self.assertEqual((review["status"], review["revision"]), ("pending", 1))
        self.assertTrue(source.is_file())
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM import_history").fetchone()[0], 0)

        self.assertEqual(job_runtime.promote_due_jobs(self.db, now=_after(35)), [])
        self.assertIsNone(claim_review_job(self.db, worker_id="worker-b", now=_after(35)))
        self.assertEqual(job_runtime.promote_due_jobs(self.db, now=_after(36)), ["job-lease-retry"])
        claimed = claim_review_job(self.db, worker_id="worker-b", now=_after(36))
        self.assertEqual(claimed["id"], "job-lease-retry")
        job = self.db.conn.execute("SELECT status, attempt_count FROM jobs WHERE id='job-lease-retry'").fetchone()
        self.assertEqual((job["status"], job["attempt_count"]), ("running", 2))
        retry = process_review_job(
            self.db,
            "job-lease-retry",
            worker_id="worker-b",
            inbox_dir=self.inbox,
            quarantine_dir=self.quarantine,
            now=_after(36),
        )
        self.assertEqual(retry["status"], "succeeded")
        job = self.db.conn.execute("SELECT status, attempt_count FROM jobs WHERE id='job-lease-retry'").fetchone()
        self.assertEqual((job["status"], job["attempt_count"]), ("succeeded", 2))
        attempts = [
            (row["attempt_number"], row["status"])
            for row in self.db.conn.execute("SELECT attempt_number, status FROM job_attempts WHERE job_id='job-lease-retry' ORDER BY id")
        ]
        self.assertEqual(attempts, [(1, "interrupted"), (2, "succeeded")])
        destination = self.inbox / source.name
        self.assertTrue(destination.is_file())
        self.assertFalse(source.exists())
        review = self.db.conn.execute("SELECT status, revision FROM review_queue WHERE id=1").fetchone()
        self.assertEqual((review["status"], review["revision"]), ("queued", 2))
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM import_history").fetchone()[0], 1)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM jobs WHERE type='ingest.process'").fetchone()[0], 1)
        self.assertIsNotNone(self.db.get_override("sha-1"))

    def test_review_worker_rejects_yandex_match_kind(self):
        source = self.seed_review()
        self.db.conn.execute(
            "UPDATE review_queue SET review_kind='yandex_match', connection_id='default', track_id='101:201' WHERE id=1"
        )
        self.db.conn.commit()
        self.queue_job(
            "job-yandex-match",
            "approve",
            metadata={"artist": "Artist", "title": "Song", "album": "Album"},
        )
        claimed = claim_review_job(self.db, worker_id="worker-a")
        self.assertEqual(claimed["id"], "job-yandex-match")

        result = process_review_job(
            self.db,
            "job-yandex-match",
            worker_id="worker-a",
            inbox_dir=self.inbox,
            quarantine_dir=self.quarantine,
        )

        self.assertEqual(result["status"], "failed_terminal")
        self.assertEqual(result["error_code"], "review_kind_not_supported")
        job = self.db.conn.execute(
            "SELECT status, error_code, error_summary FROM jobs WHERE id='job-yandex-match'"
        ).fetchone()
        self.assertEqual((job["status"], job["error_code"]), ("failed_terminal", "review_kind_not_supported"))
        self.assertNotIn(str(self.tmp.name), job["error_summary"])
        review = self.db.conn.execute("SELECT status, revision FROM review_queue WHERE id=1").fetchone()
        self.assertEqual((review["status"], review["revision"]), ("pending", 1))
        self.assertTrue(source.is_file())
        self.assertEqual(source.read_bytes(), b"audio-bytes")
        self.assertEqual(list(self.inbox.iterdir()), [])
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM jobs WHERE type='ingest.process'").fetchone()[0], 0)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM manual_overrides").fetchone()[0], 0)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM import_history").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
