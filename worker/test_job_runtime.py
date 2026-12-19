import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from unittest.mock import patch

import job_runtime
from catalog_core import CatalogDB
from job_runtime import (
    DEFAULT_POLICIES,
    HeartbeatThread,
    RetryableJobError,
    RetryPolicy,
    TerminalJobError,
    calculate_retry_delay,
    claim_next_job,
    enqueue_ingest_job,
    fail_job,
    finish_job_success,
    heartbeat_seconds_from_env,
    ingest_snapshot_identity,
    insert_ingest_job,
    lease_seconds_from_env,
    load_job,
    mark_worker_stopped,
    parse_retry_after,
    policy_for,
    promote_due_jobs,
    recover_expired_jobs,
    refresh_worker,
    register_worker,
    worker_id_from_env,
)

STAMP = "2026-01-01T00:00:00+00:00"


def _after(seconds, base=STAMP):
    return (datetime.fromisoformat(base) + timedelta(seconds=seconds)).isoformat(timespec="seconds")


class RetryPolicyTests(unittest.TestCase):
    def test_default_policies_match_runtime_contract(self):
        self.assertEqual(DEFAULT_POLICIES["ingest.process"], RetryPolicy(5, 30, 3600))
        self.assertEqual(DEFAULT_POLICIES["review.apply"], RetryPolicy(3, 5, 300))
        self.assertEqual(policy_for("ingest.process", env={}), RetryPolicy(5, 30, 3600))
        self.assertEqual(policy_for("review.apply", env={}), RetryPolicy(3, 5, 300))

    def test_policy_for_honors_max_attempt_env_overrides_and_ignores_invalid_values(self):
        env = {
            "MUSIC_INGEST_MAX_ATTEMPTS": "8",
            "MUSIC_REVIEW_MAX_ATTEMPTS": "4",
        }
        self.assertEqual(policy_for("ingest.process", env=env), RetryPolicy(8, 30, 3600))
        self.assertEqual(policy_for("review.apply", env=env), RetryPolicy(4, 5, 300))
        invalid = {
            "MUSIC_INGEST_MAX_ATTEMPTS": "not-a-number",
            "MUSIC_REVIEW_MAX_ATTEMPTS": "0",
        }
        self.assertEqual(policy_for("ingest.process", env=invalid).max_attempts, 5)
        self.assertEqual(policy_for("review.apply", env=invalid).max_attempts, 3)

    def test_job_error_types_preserve_safe_fields(self):
        retryable = RetryableJobError("upstream_unavailable", "Try later.", retry_after=45)
        self.assertEqual(retryable.code, "upstream_unavailable")
        self.assertEqual(retryable.summary, "Try later.")
        self.assertEqual(retryable.retry_after, 45)
        terminal = TerminalJobError("file_missing", "Source file is missing.")
        self.assertEqual(terminal.code, "file_missing")
        self.assertEqual(terminal.summary, "Source file is missing.")


class RetryTimingTests(unittest.TestCase):
    def test_parse_retry_after_accepts_seconds_and_http_dates_and_caps_value(self):
        self.assertEqual(parse_retry_after("60", now=STAMP), 60)
        self.assertEqual(parse_retry_after(60, now=STAMP), 60)
        future = datetime(2026, 1, 1, 0, 1, 30, tzinfo=timezone.utc)
        self.assertEqual(parse_retry_after(format_datetime(future, usegmt=True), now=STAMP), 90)
        self.assertEqual(parse_retry_after("999999", now=STAMP), 86400)
        self.assertIsNone(parse_retry_after("0", now=STAMP))
        self.assertIsNone(parse_retry_after(0, now=STAMP))
        self.assertIsNone(parse_retry_after("-5", now=STAMP))
        self.assertIsNone(parse_retry_after(-5, now=STAMP))
        self.assertIsNone(parse_retry_after("not-a-date", now=STAMP))
        self.assertIsNone(parse_retry_after(None, now=STAMP))
        past = datetime(2025, 12, 31, 23, 59, 0, tzinfo=timezone.utc)
        self.assertIsNone(parse_retry_after(format_datetime(past, usegmt=True), now=STAMP))

    def test_calculate_retry_delay_uses_exponential_backoff_jitter_and_retry_after(self):
        policy = RetryPolicy(5, 30, 3600)
        self.assertEqual(calculate_retry_delay(1, policy, rng=lambda: 0.0), 30)
        self.assertEqual(calculate_retry_delay(2, policy, rng=lambda: 0.0), 60)
        self.assertEqual(calculate_retry_delay(3, policy, rng=lambda: 0.0), 120)
        self.assertEqual(calculate_retry_delay(1, policy, rng=lambda: 1.0), 36)
        self.assertEqual(calculate_retry_delay(10, policy, rng=lambda: 0.0), 3600)
        self.assertEqual(calculate_retry_delay(10, policy, rng=lambda: 1.0), 3600)
        small = RetryPolicy(3, 5, 300)
        self.assertEqual(calculate_retry_delay(1, small, retry_after=7200, rng=lambda: 0.0), 7200)
        self.assertEqual(calculate_retry_delay(1, small, retry_after=100000, rng=lambda: 0.0), 86400)
        self.assertEqual(calculate_retry_delay(1, small, retry_after=0, rng=lambda: 0.0), 5)


class JobRuntimeDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "catalog.sqlite3"
        self.db = CatalogDB(self.db_path)
        self.addCleanup(self.db.close)

    def _job(self, job_id):
        row = self.db.conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return dict(row) if row is not None else None

    def _events(self, job_id):
        return [
            dict(row)
            for row in self.db.conn.execute(
                "SELECT event, from_status, to_status, details_json FROM job_events "
                "WHERE job_id=? ORDER BY id",
                (job_id,),
            ).fetchall()
        ]

    def _attempts(self, job_id):
        return [
            dict(row)
            for row in self.db.conn.execute(
                "SELECT * FROM job_attempts WHERE job_id=? ORDER BY id",
                (job_id,),
            ).fetchall()
        ]

    def _audits(self, job_id):
        return [
            dict(row)
            for row in self.db.conn.execute(
                "SELECT * FROM audit_events WHERE job_id=? ORDER BY id",
                (job_id,),
            ).fetchall()
        ]

    def _heartbeat(self, worker_id, *, last_success_job_id=None, last_success_at=None, status="running"):
        self.db.conn.execute(
            "INSERT INTO worker_heartbeats(worker_id, started_at, heartbeat_at, status, "
            "current_job_id, current_job_type, last_success_job_id, last_success_job_type, "
            "last_success_at, last_error_code, last_error_summary, updated_at) "
            "VALUES(?,?,?,?,NULL,NULL,?,?,?,NULL,NULL,?)",
            (
                worker_id,
                STAMP,
                STAMP,
                status,
                last_success_job_id,
                "ingest.process" if last_success_job_id else None,
                last_success_at,
                STAMP,
            ),
        )
        self.db.conn.commit()

    def _enqueue(self, path="inbox/a.flac", size=123, mtime_ns=456, **kwargs):
        return enqueue_ingest_job(
            self.db,
            inbox_path=path,
            size=size,
            mtime_ns=mtime_ns,
            now=kwargs.pop("now", STAMP),
            **kwargs,
        )

    def test_enqueue_ingest_job_creates_one_snapshot_job_and_blocks_duplicates(self):
        job_id = self._enqueue()
        self.assertTrue(job_id.startswith("job_"))
        self.assertEqual(len(job_id), 36)
        job = self._job(job_id)
        self.assertEqual(job["type"], "ingest.process")
        self.assertEqual(job["status"], "queued")
        self.assertEqual(job["entity_type"], "inbox_file")
        self.assertEqual(job["entity_id"], "inbox/a.flac|123|456")
        self.assertEqual(job["max_attempts"], 5)
        self.assertEqual(
            json.loads(job["payload_json"]),
            {"inbox_path": "inbox/a.flac", "size": 123, "mtime_ns": 456},
        )
        events = self._events(job_id)
        self.assertEqual([event["event"] for event in events], ["created"])
        self.assertEqual((events[0]["from_status"], events[0]["to_status"]), (None, "queued"))

        self.assertIsNone(self._enqueue())
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 1)

        self.db.conn.execute("UPDATE jobs SET status='failed_terminal' WHERE id=?", (job_id,))
        self.db.conn.commit()
        self.assertIsNone(self._enqueue())

        legacy_id = "job_legacy"
        self.db.conn.execute(
            "INSERT INTO jobs(id, type, status, payload_json, entity_type, entity_id, "
            "created_at, updated_at) VALUES(?, 'ingest.process', 'queued', ?, 'inbox', ?, ?, ?)",
            (
                legacy_id,
                json.dumps({"inbox_path": "inbox/legacy.flac"}),
                "inbox/legacy.flac",
                STAMP,
                STAMP,
            ),
        )
        self.db.conn.commit()
        self.assertIsNone(
            enqueue_ingest_job(
                self.db,
                inbox_path="inbox/legacy.flac",
                size=999,
                mtime_ns=1000,
                now=STAMP,
            )
        )
        self.db.conn.execute("UPDATE jobs SET status='cancelled' WHERE id=?", (legacy_id,))
        self.db.conn.commit()
        new_id = enqueue_ingest_job(
            self.db,
            inbox_path="inbox/legacy.flac",
            size=999,
            mtime_ns=1000,
            now=STAMP,
        )
        self.assertIsNotNone(new_id)
        self.assertEqual(self._job(new_id)["entity_id"], "inbox/legacy.flac|999|1000")

    def test_insert_ingest_job_does_not_commit_and_keeps_logical_payload(self):
        self.db.conn.execute(
            "INSERT INTO review_queue(id, reason, details_json, status, created_at) "
            "VALUES(7, 'metadata_review', '{}', 'pending', ?)",
            (STAMP,),
        )
        self.db.conn.commit()
        job_id = insert_ingest_job(
            self.db,
            inbox_path="b.flac",
            size=10,
            mtime_ns=20,
            review_id=7,
            source="review.apply",
            now=STAMP,
        )
        self.assertTrue(self.db.conn.in_transaction)
        second = CatalogDB(self.db_path)
        try:
            self.assertEqual(
                second.conn.execute("SELECT COUNT(*) FROM jobs WHERE id=?", (job_id,)).fetchone()[0],
                0,
            )
        finally:
            second.close()
        self.db.conn.commit()
        job = self._job(job_id)
        self.assertEqual(job["review_id"], 7)
        self.assertEqual(job["entity_type"], "inbox_file")
        self.assertEqual(job["entity_id"], "inbox/b.flac|10|20")
        self.assertEqual(
            json.loads(job["payload_json"]),
            {
                "inbox_path": "inbox/b.flac",
                "size": 10,
                "mtime_ns": 20,
                "review_id": 7,
                "source": "review.apply",
            },
        )
        self.assertEqual(
            ingest_snapshot_identity("inbox/b.flac", 10, 20),
            "inbox/b.flac|10|20",
        )
        self.assertEqual([event["event"] for event in self._events(job_id)], ["created"])

    def test_claim_next_job_is_atomic_and_promote_due_jobs_requeues_only_due(self):
        job_id = self._enqueue()
        second = CatalogDB(self.db_path)
        try:
            first_claim = claim_next_job(
                self.db, "worker-a", lease_seconds=100, now=STAMP
            )
            second_claim = claim_next_job(
                second, "worker-b", lease_seconds=100, now=STAMP
            )
        finally:
            second.close()
        self.assertIsNotNone(first_claim)
        self.assertIsNone(second_claim)
        self.assertEqual(first_claim["id"], job_id)
        self.assertEqual(first_claim["payload"]["inbox_path"], "inbox/a.flac")
        job = self._job(job_id)
        self.assertEqual(job["status"], "running")
        self.assertEqual(job["worker_id"], "worker-a")
        self.assertEqual(job["attempt_count"], 1)
        self.assertEqual(job["started_at"], STAMP)
        self.assertEqual(job["lease_until"], _after(100))
        attempts = self._attempts(job_id)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]["status"], "running")
        self.assertEqual(attempts[0]["attempt_number"], 1)
        self.assertEqual(attempts[0]["worker_id"], "worker-a")
        events = self._events(job_id)
        self.assertEqual([event["event"] for event in events], ["created", "claimed"])
        claimed = events[-1]
        self.assertEqual((claimed["from_status"], claimed["to_status"]), ("queued", "running"))
        self.assertEqual(json.loads(claimed["details_json"]), {"worker_id": "worker-a"})

        other_id = self._enqueue(path="inbox/b.flac", size=1, mtime_ns=2)
        self.db.conn.execute(
            "UPDATE jobs SET status='failed_retryable', next_run_at=? WHERE id=?",
            (_after(60), job_id),
        )
        self.db.conn.execute(
            "UPDATE jobs SET status='failed_retryable', next_run_at=? WHERE id=?",
            (STAMP, other_id),
        )
        self.db.conn.execute("UPDATE jobs SET attempt_count=1 WHERE id=?", (other_id,))
        self.db.conn.commit()
        self.assertIsNone(claim_next_job(self.db, "worker-c", now=STAMP))
        promoted = promote_due_jobs(self.db, now=STAMP)
        self.assertEqual(promoted, [other_id])
        self.assertEqual(self._job(other_id)["status"], "queued")
        self.assertEqual(self._job(job_id)["status"], "failed_retryable")
        events = self._events(other_id)
        self.assertEqual(events[-1]["event"], "retry_ready")
        self.assertEqual(
            (events[-1]["from_status"], events[-1]["to_status"]),
            ("failed_retryable", "queued"),
        )
        loaded = load_job(self.db, other_id)
        self.assertEqual(loaded["id"], other_id)
        self.assertIsNone(load_job(self.db, "job_missing"))

    def test_fail_job_schedules_retry_with_safe_event_audit_and_heartbeat(self):
        self._heartbeat(
            "worker-a",
            last_success_job_id="job_old",
            last_success_at="2025-12-31T23:00:00+00:00",
        )
        self._heartbeat(
            "worker-b",
            last_success_job_id="job_other",
            last_success_at="2025-12-31T22:00:00+00:00",
        )
        job_id = self._enqueue()
        claim_next_job(self.db, "worker-a", lease_seconds=60, now=STAMP)
        audit = {
            "action": "ingest.process.failed",
            "entity_type": "inbox_file",
            "entity_id": "inbox/a.flac",
            "safe_details": {
                "inbox_path": "/home/user/inbox/a.flac",
                "payload": {"inbox_path": "inbox/a.flac"},
                "token": "secret-token",
                "code": "upstream_unavailable",
            },
        }
        result = fail_job(
            self.db,
            job_id,
            "worker-a",
            "upstream_unavailable",
            "MusicBrainz temporarily unavailable.",
            retryable=True,
            retry_after=45,
            now=STAMP,
            audit=audit,
        )
        self.assertEqual(result["job_id"], job_id)
        self.assertEqual(result["status"], "failed_retryable")
        job = self._job(job_id)
        self.assertEqual(job["status"], "failed_retryable")
        self.assertEqual(job["error_code"], "upstream_unavailable")
        self.assertEqual(job["error_summary"], "MusicBrainz temporarily unavailable.")
        self.assertEqual(job["next_run_at"], _after(45))
        self.assertIsNone(job["lease_until"])
        self.assertIsNone(job["finished_at"])
        attempts = self._attempts(job_id)
        self.assertEqual(attempts[-1]["status"], "failed_retryable")
        self.assertEqual(attempts[-1]["error_code"], "upstream_unavailable")
        self.assertEqual(attempts[-1]["finished_at"], STAMP)
        events = self._events(job_id)
        self.assertEqual(events[-1]["event"], "retry_scheduled")
        self.assertEqual(
            (events[-1]["from_status"], events[-1]["to_status"]),
            ("running", "failed_retryable"),
        )
        event_details = json.loads(events[-1]["details_json"])
        self.assertEqual(event_details["error_code"], "upstream_unavailable")
        self.assertEqual(event_details["next_run_at"], _after(45))
        audits = self._audits(job_id)
        self.assertEqual(len(audits), 1)
        audit_row = audits[0]
        self.assertEqual(audit_row["action"], "ingest.process.failed")
        self.assertEqual(audit_row["outcome"], "failed")
        self.assertEqual(audit_row["actor_type"], "worker")
        self.assertEqual(audit_row["actor_id"], "worker-a")
        self.assertEqual(audit_row["entity_type"], "inbox_file")
        self.assertEqual(audit_row["entity_id"], "inbox/a.flac")
        safe_details_raw = audit_row["safe_details_json"]
        self.assertNotIn("/home/user", safe_details_raw)
        self.assertNotIn("secret-token", safe_details_raw)
        self.assertNotIn('"payload"', safe_details_raw)
        safe_details = json.loads(safe_details_raw)
        self.assertEqual(safe_details["error_code"], "upstream_unavailable")
        self.assertEqual(safe_details["code"], "upstream_unavailable")
        self.assertEqual(safe_details["error_summary"], "MusicBrainz temporarily unavailable.")
        worker_a = self.db.conn.execute(
            "SELECT * FROM worker_heartbeats WHERE worker_id='worker-a'"
        ).fetchone()
        self.assertEqual(worker_a["last_error_code"], "upstream_unavailable")
        self.assertEqual(worker_a["last_error_summary"], "MusicBrainz temporarily unavailable.")
        self.assertEqual(worker_a["last_success_job_id"], "job_old")
        self.assertEqual(worker_a["last_success_job_type"], "ingest.process")
        self.assertEqual(worker_a["last_success_at"], "2025-12-31T23:00:00+00:00")
        worker_b = self.db.conn.execute(
            "SELECT * FROM worker_heartbeats WHERE worker_id='worker-b'"
        ).fetchone()
        self.assertIsNone(worker_b["last_error_code"])
        self.assertEqual(worker_b["last_success_job_id"], "job_other")

    def test_fail_job_redacts_host_paths_and_tokens_from_stored_text(self):
        job_id = self._enqueue(path="inbox/secret.flac", size=1, mtime_ns=1)
        claim_next_job(self.db, "worker-a", lease_seconds=60, now=STAMP)
        fail_job(
            self.db,
            job_id,
            "worker-a",
            "upstream_unavailable",
            "Request failed at /home/user/inbox/secret.flac with Bearer abc123",
            retryable=False,
            now=STAMP,
            audit={
                "action": "ingest.process.failed",
                "safe_details": {
                    "note": "moved from /home/user/inbox/secret.flac",
                    "token": "secret-token",
                },
            },
        )
        job = self._job(job_id)
        self.assertNotIn("/home/user", job["error_summary"])
        self.assertNotIn("abc123", job["error_summary"])
        self.assertIn("[redacted]", job["error_summary"])
        attempt = self._attempts(job_id)[-1]
        self.assertNotIn("/home/user", attempt["error_summary"])
        audit = self._audits(job_id)[-1]
        self.assertNotIn("/home/user", audit["safe_details_json"])
        self.assertNotIn("secret-token", audit["safe_details_json"])
        self.assertEqual(json.loads(audit["safe_details_json"])["note"], "moved from [redacted]")

    def test_fail_job_redacts_paths_after_separators_and_sanitizes_keys_and_error_code(self):
        self._heartbeat("worker-a")
        job_id = self._enqueue(path="inbox/separators.flac", size=1, mtime_ns=1)
        claim_next_job(self.db, "worker-a", lease_seconds=60, now=STAMP)
        fail_job(
            self.db,
            job_id,
            "worker-a",
            "failed:/home/user/secret.flac",
            "failed:/home/user/secret.flac, /home/user/other.flac; /home/user/third.flac",
            retryable=False,
            now=STAMP,
            audit={
                "safe_details": {
                    "files": {
                        "/home/user/secret.flac": 1,
                        "moved:/home/user/other.flac": 2,
                    },
                    "list": "first:/home/user/a.flac,second:/home/user/b.flac;third:/home/user/c.flac",
                }
            },
        )
        job = self._job(job_id)
        self.assertEqual(job["error_code"], "failed:[redacted]")
        self.assertEqual(
            job["error_summary"],
            "failed:[redacted], [redacted]; [redacted]",
        )
        self.assertNotIn("/home/user", job["error_code"])
        self.assertNotIn("/home/user", job["error_summary"])
        attempt = self._attempts(job_id)[-1]
        self.assertEqual(attempt["error_code"], "failed:[redacted]")
        self.assertEqual(attempt["error_summary"], job["error_summary"])
        event = self._events(job_id)[-1]
        self.assertNotIn("/home/user", event["details_json"])
        audit = self._audits(job_id)[-1]
        self.assertNotIn("/home/user", audit["safe_details_json"])
        details = json.loads(audit["safe_details_json"])
        self.assertEqual(details["files"], {"moved:[redacted]": 2})
        self.assertEqual(
            details["list"],
            "first:[redacted],second:[redacted];third:[redacted]",
        )
        heartbeat = self.db.conn.execute(
            "SELECT * FROM worker_heartbeats WHERE worker_id='worker-a'"
        ).fetchone()
        self.assertEqual(heartbeat["last_error_code"], "failed:[redacted]")
        self.assertEqual(heartbeat["last_error_summary"], job["error_summary"])

    def test_fail_job_truncates_sanitized_error_code(self):
        job_id = self._enqueue(path="inbox/long-code.flac", size=1, mtime_ns=1)
        claim_next_job(self.db, "worker-a", lease_seconds=60, now=STAMP)
        result = fail_job(
            self.db,
            job_id,
            "worker-a",
            "e" * 250,
            "Safe summary.",
            retryable=False,
            now=STAMP,
        )
        self.assertEqual(len(result["error_code"]), 100)
        job = self._job(job_id)
        self.assertEqual(job["error_code"], "e" * 100)
        self.assertEqual(self._attempts(job_id)[-1]["error_code"], "e" * 100)

    def test_fail_job_terminal_paths_clear_result_and_truncate_summary(self):
        job_id = self._enqueue(path="inbox/max.flac", size=1, mtime_ns=2)
        self.db.conn.execute("UPDATE jobs SET max_attempts=1 WHERE id=?", (job_id,))
        self.db.conn.commit()
        claim_next_job(self.db, "worker-a", lease_seconds=60, now=STAMP)
        self.db.conn.execute(
            "UPDATE jobs SET result_json=? WHERE id=?",
            (json.dumps({"outcome": "partial"}), job_id),
        )
        self.db.conn.commit()
        long_summary = "x" * 700
        result = fail_job(
            self.db,
            job_id,
            "worker-a",
            "upstream_unavailable",
            long_summary,
            retryable=True,
            now=STAMP,
            clear_result=True,
        )
        self.assertEqual(result["status"], "failed_terminal")
        job = self._job(job_id)
        self.assertEqual(job["status"], "failed_terminal")
        self.assertEqual(job["finished_at"], STAMP)
        self.assertEqual(job["error_summary"], "x" * 500)
        self.assertIsNone(job["result_json"])
        self.assertIsNone(job["lease_until"])
        self.assertIsNone(job["next_run_at"])
        attempts = self._attempts(job_id)
        self.assertEqual(attempts[-1]["status"], "failed_terminal")
        self.assertEqual(attempts[-1]["error_summary"], "x" * 500)
        self.assertEqual(attempts[-1]["finished_at"], STAMP)
        events = self._events(job_id)
        self.assertEqual(events[-1]["event"], "failed")
        self.assertEqual(
            (events[-1]["from_status"], events[-1]["to_status"]),
            ("running", "failed_terminal"),
        )
        audit = self._audits(job_id)[-1]
        self.assertEqual(audit["outcome"], "failed")
        details = json.loads(audit["safe_details_json"])
        self.assertEqual(details["error_summary"], "x" * 500)

    def test_fail_job_permanent_failure_and_terminal_callback_transaction(self):
        job_id = self._enqueue(path="inbox/permanent.flac", size=3, mtime_ns=4)
        claim_next_job(self.db, "worker-a", lease_seconds=60, now=STAMP)
        seen = []

        def callback():
            seen.append(self.db.conn.in_transaction)
            self.db.conn.execute(
                "INSERT INTO audit_events(occurred_at, actor_type, actor_id, action, outcome) "
                "VALUES(?, 'worker', 'worker-a', 'review.failed', 'failed')",
                (STAMP,),
            )

        result = fail_job(
            self.db,
            job_id,
            "worker-a",
            "file_missing",
            "Source file is missing.",
            retryable=False,
            now=STAMP,
            terminal_callback=callback,
        )
        self.assertEqual(result["status"], "failed_terminal")
        self.assertEqual(seen, [True])
        self.assertEqual(
            self.db.conn.execute(
                "SELECT COUNT(*) FROM audit_events WHERE action='review.failed'"
            ).fetchone()[0],
            1,
        )
        self.assertEqual(self._job(job_id)["status"], "failed_terminal")
        self.assertEqual(self._attempts(job_id)[-1]["status"], "failed_terminal")
        self.assertEqual(self._events(job_id)[-1]["event"], "failed")

        second_id = self._enqueue(path="inbox/rollback.flac", size=5, mtime_ns=6)
        claim_next_job(self.db, "worker-a", lease_seconds=60, now=STAMP)

        def failing_callback():
            raise RuntimeError("callback failed")

        with self.assertRaises(RuntimeError):
            fail_job(
                self.db,
                second_id,
                "worker-a",
                "file_missing",
                "Source file is missing.",
                retryable=False,
                now=STAMP,
                terminal_callback=failing_callback,
            )
        self.assertEqual(self._job(second_id)["status"], "running")
        self.assertEqual(self._attempts(second_id)[-1]["status"], "running")
        self.assertEqual(self._events(second_id)[-1]["event"], "claimed")

    def test_finish_job_success_leaves_commit_to_caller_and_updates_matching_heartbeat(self):
        self._heartbeat(
            "worker-a",
            last_success_job_id="job_old",
            last_success_at="2025-12-31T23:00:00+00:00",
        )
        self._heartbeat(
            "worker-b",
            last_success_job_id="job_other",
            last_success_at="2025-12-31T22:00:00+00:00",
        )
        job_id = self._enqueue()
        claim_next_job(self.db, "worker-a", lease_seconds=60, now=STAMP)
        result = {"outcome": "imported", "inbox_path": "inbox/a.flac", "file_id": 12}
        audit = {
            "action": "ingest.process.succeeded",
            "entity_type": "inbox_file",
            "entity_id": "inbox/a.flac",
            "details": {
                "outcome": "imported",
                "token": "secret-token",
                "host_path": "/home/user/inbox/a.flac",
            },
        }
        self.db.conn.execute("BEGIN IMMEDIATE")
        returned = finish_job_success(
            self.db, job_id, "worker-a", result, now=STAMP, audit=audit
        )
        self.assertEqual(returned["status"], "succeeded")
        self.assertTrue(self.db.conn.in_transaction)
        self.db.conn.rollback()
        self.assertEqual(self._job(job_id)["status"], "running")
        self.assertEqual(self._attempts(job_id)[-1]["status"], "running")
        self.assertEqual(self._audits(job_id), [])
        heartbeat = self.db.conn.execute(
            "SELECT last_success_job_id FROM worker_heartbeats WHERE worker_id='worker-a'"
        ).fetchone()
        self.assertEqual(heartbeat["last_success_job_id"], "job_old")

        self.db.conn.execute("BEGIN IMMEDIATE")
        finish_job_success(self.db, job_id, "worker-a", result, now=STAMP, audit=audit)
        self.db.conn.commit()
        job = self._job(job_id)
        self.assertEqual(job["status"], "succeeded")
        self.assertEqual(job["finished_at"], STAMP)
        self.assertIsNone(job["lease_until"])
        self.assertEqual(json.loads(job["result_json"]), result)
        attempts = self._attempts(job_id)
        self.assertEqual(attempts[-1]["status"], "succeeded")
        self.assertEqual(attempts[-1]["finished_at"], STAMP)
        events = self._events(job_id)
        self.assertEqual(events[-1]["event"], "completed")
        self.assertEqual(
            (events[-1]["from_status"], events[-1]["to_status"]),
            ("running", "succeeded"),
        )
        audits = self._audits(job_id)
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["action"], "ingest.process.succeeded")
        self.assertEqual(audits[0]["outcome"], "succeeded")
        safe_details = audits[0]["safe_details_json"]
        self.assertNotIn("/home/user", safe_details)
        self.assertNotIn("secret-token", safe_details)
        self.assertEqual(json.loads(safe_details)["outcome"], "imported")
        worker_a = self.db.conn.execute(
            "SELECT * FROM worker_heartbeats WHERE worker_id='worker-a'"
        ).fetchone()
        self.assertEqual(worker_a["last_success_job_id"], job_id)
        self.assertEqual(worker_a["last_success_job_type"], "ingest.process")
        self.assertEqual(worker_a["last_success_at"], STAMP)
        self.assertEqual(worker_a["updated_at"], STAMP)
        worker_b = self.db.conn.execute(
            "SELECT * FROM worker_heartbeats WHERE worker_id='worker-b'"
        ).fetchone()
        self.assertEqual(worker_b["last_success_job_id"], "job_other")
        self.assertEqual(worker_b["last_success_at"], "2025-12-31T22:00:00+00:00")

        second_id = self._enqueue(path="inbox/b.flac", size=1, mtime_ns=2)
        claim_next_job(self.db, "worker-a", lease_seconds=60, now=STAMP)
        self.db.conn.execute("BEGIN IMMEDIATE")
        finish_job_success(
            self.db,
            second_id,
            "worker-a",
            {"outcome": "imported"},
            now=_after(30),
            update_last_success=False,
        )
        self.db.conn.commit()
        worker_a = self.db.conn.execute(
            "SELECT * FROM worker_heartbeats WHERE worker_id='worker-a'"
        ).fetchone()
        self.assertEqual(worker_a["last_success_job_id"], job_id)
        self.assertEqual(worker_a["last_success_at"], STAMP)

    def test_finish_job_success_sanitizes_result_keys_and_values(self):
        job_id = self._enqueue(path="inbox/result-keys.flac", size=1, mtime_ns=1)
        claim_next_job(self.db, "worker-a", lease_seconds=60, now=STAMP)
        self.db.conn.execute("BEGIN IMMEDIATE")
        returned = finish_job_success(
            self.db,
            job_id,
            "worker-a",
            {
                "files": {
                    "/home/user/secret.flac": 1,
                    "moved:/home/user/other.flac": 2,
                },
                "summary": "failed:/home/user/secret.flac",
            },
            now=STAMP,
        )
        self.db.conn.commit()
        self.assertEqual(returned["status"], "succeeded")
        job = self._job(job_id)
        self.assertNotIn("/home/user", job["result_json"])
        self.assertEqual(
            json.loads(job["result_json"]),
            {
                "files": {"moved:[redacted]": 2},
                "summary": "failed:[redacted]",
            },
        )
        self.assertNotIn("/home/user", self._events(job_id)[-1]["details_json"])
        self.assertNotIn("/home/user", self._audits(job_id)[-1]["safe_details_json"])

    def test_finish_job_success_fences_ownership_and_terminal_state(self):
        self._heartbeat("worker-a")
        self._heartbeat("worker-b")
        job_id = self._enqueue(path="inbox/fence-success.flac", size=1, mtime_ns=1)
        claim_next_job(self.db, "worker-a", lease_seconds=60, now=STAMP)

        self.db.conn.execute("BEGIN IMMEDIATE")
        wrong_worker = finish_job_success(
            self.db, job_id, "worker-b", {"outcome": "imported"}, now=_after(1)
        )
        self.db.conn.rollback()
        self.assertEqual(wrong_worker["status"], "rejected")
        self.assertEqual(wrong_worker["current_status"], "running")
        self.assertEqual(wrong_worker["error_code"], "job_not_owned")
        job = self._job(job_id)
        self.assertEqual((job["status"], job["worker_id"]), ("running", "worker-a"))
        self.assertIsNone(job["result_json"])
        self.assertEqual(
            [event["event"] for event in self._events(job_id)],
            ["created", "claimed"],
        )
        self.assertEqual(self._audits(job_id), [])
        self.assertEqual(self._attempts(job_id)[-1]["status"], "running")
        worker_b = self.db.conn.execute(
            "SELECT last_success_job_id FROM worker_heartbeats WHERE worker_id='worker-b'"
        ).fetchone()
        self.assertIsNone(worker_b["last_success_job_id"])

        recover_expired_jobs(self.db, now=_after(60))
        promote_due_jobs(self.db, now=_after(1000))
        reclaimed = claim_next_job(
            self.db, "worker-b", lease_seconds=60, now=_after(1000)
        )
        self.assertEqual(reclaimed["id"], job_id)
        events_before = self._events(job_id)
        audits_before = self._audits(job_id)
        self.db.conn.execute("BEGIN IMMEDIATE")
        stale_worker = finish_job_success(
            self.db, job_id, "worker-a", {"outcome": "stale"}, now=_after(1001)
        )
        self.db.conn.rollback()
        self.assertEqual(stale_worker["status"], "rejected")
        self.assertEqual(stale_worker["current_status"], "running")
        job = self._job(job_id)
        self.assertEqual((job["status"], job["worker_id"]), ("running", "worker-b"))
        self.assertEqual(job["attempt_count"], 2)
        self.assertEqual(self._events(job_id), events_before)
        self.assertEqual(self._audits(job_id), audits_before)

        self.db.conn.execute("BEGIN IMMEDIATE")
        finished = finish_job_success(
            self.db, job_id, "worker-b", {"outcome": "imported"}, now=_after(1002)
        )
        self.db.conn.commit()
        self.assertEqual(finished["status"], "succeeded")
        result_before = self._job(job_id)["result_json"]
        events_before = self._events(job_id)
        audits_before = self._audits(job_id)
        heartbeat_before = dict(
            self.db.conn.execute(
                "SELECT * FROM worker_heartbeats WHERE worker_id='worker-b'"
            ).fetchone()
        )
        self.db.conn.execute("BEGIN IMMEDIATE")
        repeated = finish_job_success(
            self.db, job_id, "worker-b", {"outcome": "again"}, now=_after(1003)
        )
        self.db.conn.rollback()
        self.assertEqual(repeated["status"], "rejected")
        self.assertEqual(repeated["current_status"], "succeeded")
        self.assertEqual(self._job(job_id)["result_json"], result_before)
        self.assertEqual(self._events(job_id), events_before)
        self.assertEqual(self._audits(job_id), audits_before)
        heartbeat_after = dict(
            self.db.conn.execute(
                "SELECT * FROM worker_heartbeats WHERE worker_id='worker-b'"
            ).fetchone()
        )
        self.assertEqual(heartbeat_after, heartbeat_before)

    def test_fail_job_fences_ownership_and_terminal_state(self):
        self._heartbeat("worker-a")
        self._heartbeat("worker-b")
        queued_id = self._enqueue(path="inbox/fence-queued.flac", size=1, mtime_ns=1)
        queued_result = fail_job(
            self.db,
            queued_id,
            "worker-a",
            "file_missing",
            "Queued job is not owned.",
            retryable=False,
            now=STAMP,
        )
        self.assertEqual(queued_result["status"], "rejected")
        self.assertEqual(queued_result["current_status"], "queued")
        self.assertEqual(self._job(queued_id)["status"], "queued")
        self.assertEqual(
            [event["event"] for event in self._events(queued_id)], ["created"]
        )
        self.assertEqual(self._attempts(queued_id), [])
        self.db.conn.execute(
            "UPDATE jobs SET status='cancelled' WHERE id=?", (queued_id,)
        )
        self.db.conn.commit()

        job_id = self._enqueue(path="inbox/fence-fail.flac", size=2, mtime_ns=2)
        claim_next_job(self.db, "worker-a", lease_seconds=60, now=STAMP)
        events_before = self._events(job_id)
        wrong_worker = fail_job(
            self.db,
            job_id,
            "worker-b",
            "upstream_unavailable",
            "Another worker owns this job.",
            retryable=True,
            now=STAMP,
        )
        self.assertEqual(wrong_worker["status"], "rejected")
        self.assertEqual(wrong_worker["current_status"], "running")
        job = self._job(job_id)
        self.assertEqual((job["status"], job["worker_id"]), ("running", "worker-a"))
        self.assertEqual(self._events(job_id), events_before)
        self.assertEqual(self._audits(job_id), [])
        self.assertEqual(self._attempts(job_id)[-1]["status"], "running")
        worker_b = self.db.conn.execute(
            "SELECT last_error_code FROM worker_heartbeats WHERE worker_id='worker-b'"
        ).fetchone()
        self.assertIsNone(worker_b["last_error_code"])

        recover_expired_jobs(self.db, now=_after(60))
        promote_due_jobs(self.db, now=_after(1000))
        claim_next_job(self.db, "worker-b", lease_seconds=60, now=_after(1000))
        events_before = self._events(job_id)
        audits_before = self._audits(job_id)
        attempts_before = self._attempts(job_id)
        callbacks = []
        stale = fail_job(
            self.db,
            job_id,
            "worker-a",
            "file_missing",
            "Stale worker failure.",
            retryable=False,
            now=_after(1001),
            terminal_callback=lambda: callbacks.append(True),
        )
        self.assertEqual(stale["status"], "rejected")
        self.assertEqual(stale["current_status"], "running")
        self.assertEqual(callbacks, [])
        job = self._job(job_id)
        self.assertEqual((job["status"], job["worker_id"]), ("running", "worker-b"))
        self.assertEqual(job["attempt_count"], 2)
        self.assertEqual(self._events(job_id), events_before)
        self.assertEqual(self._audits(job_id), audits_before)
        self.assertEqual(self._attempts(job_id), attempts_before)
        worker_a = self.db.conn.execute(
            "SELECT last_error_code FROM worker_heartbeats WHERE worker_id='worker-a'"
        ).fetchone()
        self.assertIsNone(worker_a["last_error_code"])

        failed = fail_job(
            self.db,
            job_id,
            "worker-b",
            "file_missing",
            "Source file is missing.",
            retryable=False,
            now=_after(1002),
        )
        self.assertEqual(failed["status"], "failed_terminal")
        events_before = self._events(job_id)
        audits_before = self._audits(job_id)
        repeated_callbacks = []
        repeated = fail_job(
            self.db,
            job_id,
            "worker-b",
            "upstream_unavailable",
            "Repeated terminal failure.",
            retryable=True,
            now=_after(1003),
            terminal_callback=lambda: repeated_callbacks.append(True),
        )
        self.assertEqual(repeated["status"], "rejected")
        self.assertEqual(repeated["current_status"], "failed_terminal")
        self.assertEqual(repeated_callbacks, [])
        job = self._job(job_id)
        self.assertEqual(job["status"], "failed_terminal")
        self.assertEqual(job["error_code"], "file_missing")
        self.assertIsNone(job["next_run_at"])
        self.assertEqual(self._events(job_id), events_before)
        self.assertEqual(self._audits(job_id), audits_before)
        worker_b = self.db.conn.execute(
            "SELECT last_error_code FROM worker_heartbeats WHERE worker_id='worker-b'"
        ).fetchone()
        self.assertEqual(worker_b["last_error_code"], "file_missing")

        missing = fail_job(
            self.db,
            "job_missing",
            "worker-a",
            "file_missing",
            "Missing job.",
            retryable=False,
            now=STAMP,
        )
        self.assertEqual(missing["status"], "rejected")
        self.assertIsNone(missing["current_status"])

    def test_recover_expired_jobs_handles_leases_startup_exhaustion_and_move_intent(self):
        retry_id = self._enqueue(path="inbox/retry.flac", size=1, mtime_ns=1)
        claim_next_job(self.db, "worker-a", lease_seconds=60, now=STAMP)
        self.assertEqual(recover_expired_jobs(self.db, now=_after(30)), [])
        self.assertEqual(self._job(retry_id)["status"], "running")
        recovered = recover_expired_jobs(self.db, now=_after(60))
        self.assertEqual(len(recovered), 1)
        self.assertEqual(recovered[0]["job_id"], retry_id)
        self.assertEqual(recovered[0]["status"], "failed_retryable")
        job = self._job(retry_id)
        self.assertEqual(job["status"], "failed_retryable")
        self.assertEqual(job["error_code"], "lease_expired")
        self.assertIsNone(job["lease_until"])
        self.assertIsNotNone(job["next_run_at"])
        self.assertGreater(job["next_run_at"], _after(60))
        attempt = self._attempts(retry_id)[-1]
        self.assertEqual(attempt["status"], "interrupted")
        self.assertEqual(attempt["error_code"], "lease_expired")
        self.assertEqual(attempt["finished_at"], _after(60))
        self.assertEqual(self._events(retry_id)[-1]["event"], "retry_scheduled")

        startup_id = self._enqueue(path="inbox/startup.flac", size=2, mtime_ns=2)
        claim_next_job(self.db, "worker-b", lease_seconds=120, now=_after(30))
        self.assertEqual(recover_expired_jobs(self.db, now=_after(40)), [])
        startup_recovered = recover_expired_jobs(
            self.db, now=_after(40), startup=True
        )
        self.assertEqual([item["job_id"] for item in startup_recovered], [startup_id])
        startup_job = self._job(startup_id)
        self.assertEqual(startup_job["status"], "failed_retryable")
        self.assertEqual(self._attempts(startup_id)[-1]["status"], "interrupted")

        exhausted_id = self._enqueue(path="inbox/exhausted.flac", size=3, mtime_ns=3)
        self.db.conn.execute("UPDATE jobs SET max_attempts=1 WHERE id=?", (exhausted_id,))
        self.db.conn.commit()
        claim_next_job(self.db, "worker-c", lease_seconds=60, now=STAMP)
        terminal = recover_expired_jobs(self.db, now=_after(120))
        self.assertEqual([item["job_id"] for item in terminal], [exhausted_id])
        exhausted = self._job(exhausted_id)
        self.assertEqual(exhausted["status"], "failed_terminal")
        self.assertEqual(exhausted["finished_at"], _after(120))
        exhausted_attempt = self._attempts(exhausted_id)[-1]
        self.assertEqual(exhausted_attempt["status"], "interrupted")
        self.assertEqual(exhausted_attempt["error_code"], "lease_expired")
        self.assertEqual(self._events(exhausted_id)[-1]["event"], "failed")

        moving_id = self._enqueue(path="inbox/moving.flac", size=4, mtime_ns=4)
        claim_next_job(self.db, "worker-d", lease_seconds=60, now=STAMP)
        self.db.conn.execute(
            "UPDATE jobs SET result_json=? WHERE id=?",
            (json.dumps({"step": "moving", "destination": "library/moving.flac"}), moving_id),
        )
        self.db.conn.commit()
        self.assertEqual(recover_expired_jobs(self.db, now=_after(300)), [])
        self.assertEqual(
            recover_expired_jobs(self.db, now=_after(300), startup=True), []
        )
        moving = self._job(moving_id)
        self.assertEqual(moving["status"], "running")
        self.assertEqual(moving["lease_until"], _after(60))
        self.assertEqual(self._attempts(moving_id)[-1]["status"], "running")

    def test_worker_env_helpers_use_defaults_and_valid_overrides(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(worker_id_from_env(), "worker-1")
            self.assertEqual(lease_seconds_from_env(), 900)
            self.assertEqual(heartbeat_seconds_from_env(), 10)
        env = {
            "MUSIC_WORKER_ID": " worker-custom ",
            "MUSIC_JOB_LEASE_SECONDS": "120",
            "MUSIC_WORKER_HEARTBEAT_SECONDS": "5",
        }
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(worker_id_from_env(), "worker-custom")
            self.assertEqual(lease_seconds_from_env(), 120)
            self.assertEqual(heartbeat_seconds_from_env(), 5)
        invalid = {
            "MUSIC_WORKER_ID": "   ",
            "MUSIC_JOB_LEASE_SECONDS": "bad",
            "MUSIC_WORKER_HEARTBEAT_SECONDS": "0",
        }
        with patch.dict(os.environ, invalid, clear=True):
            self.assertEqual(worker_id_from_env(), "worker-1")
            self.assertEqual(lease_seconds_from_env(), 900)
            self.assertEqual(heartbeat_seconds_from_env(), 10)

    def test_register_refresh_and_stop_worker_preserve_last_success(self):
        register_worker(self.db, "worker-a", now=STAMP)
        row = self.db.conn.execute(
            "SELECT * FROM worker_heartbeats WHERE worker_id='worker-a'"
        ).fetchone()
        self.assertEqual(row["status"], "idle")
        self.assertEqual(row["started_at"], STAMP)
        self.assertEqual(row["heartbeat_at"], STAMP)
        self.assertEqual(row["updated_at"], STAMP)
        self.assertIsNone(row["current_job_id"])
        self.assertIsNone(row["current_job_type"])
        self.assertIsNone(row["last_success_job_id"])
        self.assertIsNone(row["last_success_at"])

        first_id = self._enqueue(path="inbox/one.flac", size=1, mtime_ns=1)
        claim_next_job(self.db, "worker-a", lease_seconds=60, now=STAMP)
        self.db.conn.execute("BEGIN IMMEDIATE")
        finish_job_success(self.db, first_id, "worker-a", {"outcome": "imported"}, now=_after(5))
        self.db.conn.commit()

        second_id = self._enqueue(path="inbox/two.flac", size=2, mtime_ns=2)
        claim_next_job(self.db, "worker-a", lease_seconds=60, now=_after(10))
        refresh_worker(
            self.db,
            "worker-a",
            status="running",
            current_job_id=second_id,
            current_job_type="ingest.process",
            lease_seconds=60,
            now=_after(15),
        )
        row = self.db.conn.execute(
            "SELECT * FROM worker_heartbeats WHERE worker_id='worker-a'"
        ).fetchone()
        self.assertEqual(row["status"], "running")
        self.assertEqual(row["current_job_id"], second_id)
        self.assertEqual(row["current_job_type"], "ingest.process")

        mark_worker_stopped(self.db, "worker-a", now=_after(20))
        row = self.db.conn.execute(
            "SELECT * FROM worker_heartbeats WHERE worker_id='worker-a'"
        ).fetchone()
        self.assertEqual(row["status"], "stopped")
        self.assertIsNone(row["current_job_id"])
        self.assertIsNone(row["current_job_type"])
        self.assertEqual(row["heartbeat_at"], _after(20))
        self.assertEqual(row["updated_at"], _after(20))
        self.assertEqual(row["last_success_job_id"], first_id)
        self.assertEqual(row["last_success_job_type"], "ingest.process")
        self.assertEqual(row["last_success_at"], _after(5))

        register_worker(self.db, "worker-a", now=_after(30))
        row = self.db.conn.execute(
            "SELECT * FROM worker_heartbeats WHERE worker_id='worker-a'"
        ).fetchone()
        self.assertEqual(row["status"], "idle")
        self.assertIsNone(row["current_job_id"])
        self.assertIsNone(row["current_job_type"])
        self.assertEqual(row["started_at"], _after(30))
        self.assertEqual(row["heartbeat_at"], _after(30))
        self.assertEqual(row["updated_at"], _after(30))
        self.assertEqual(row["last_success_job_id"], first_id)
        self.assertEqual(row["last_success_job_type"], "ingest.process")
        self.assertEqual(row["last_success_at"], _after(5))

    def test_refresh_worker_renews_only_owned_running_job_and_attempt_lease(self):
        register_worker(self.db, "worker-a", now=STAMP)
        register_worker(self.db, "worker-b", now=STAMP)
        job_a = self._enqueue(path="inbox/a.flac", size=1, mtime_ns=1)
        job_b = self._enqueue(path="inbox/b.flac", size=1, mtime_ns=2, now=_after(1))
        self.assertIsNotNone(claim_next_job(self.db, "worker-a", lease_seconds=60, now=STAMP))
        self.assertIsNotNone(claim_next_job(self.db, "worker-b", lease_seconds=60, now=STAMP))
        self.assertEqual(self._job(job_a)["worker_id"], "worker-a")
        self.assertEqual(self._job(job_b)["worker_id"], "worker-b")

        refresh_worker(
            self.db,
            "worker-a",
            status="running",
            current_job_id=job_a,
            current_job_type="ingest.process",
            lease_seconds=120,
            now=_after(30),
        )
        row_a = self.db.conn.execute(
            "SELECT * FROM worker_heartbeats WHERE worker_id='worker-a'"
        ).fetchone()
        self.assertEqual(row_a["heartbeat_at"], _after(30))
        self.assertEqual(row_a["updated_at"], _after(30))
        self.assertEqual(row_a["status"], "running")
        self.assertEqual(row_a["current_job_id"], job_a)
        self.assertEqual(row_a["current_job_type"], "ingest.process")
        self.assertEqual(self._job(job_a)["lease_until"], _after(150))
        self.assertEqual(self._job(job_a)["updated_at"], _after(30))
        self.assertEqual(self._attempts(job_a)[-1]["lease_until"], _after(150))
        self.assertEqual(self._attempts(job_a)[-1]["status"], "running")

        self.assertEqual(self._job(job_b)["lease_until"], _after(60))
        self.assertEqual(self._attempts(job_b)[-1]["lease_until"], _after(60))
        row_b = self.db.conn.execute(
            "SELECT * FROM worker_heartbeats WHERE worker_id='worker-b'"
        ).fetchone()
        self.assertEqual(row_b["heartbeat_at"], STAMP)
        self.assertEqual(row_b["status"], "idle")
        self.assertIsNone(row_b["current_job_id"])

        refresh_worker(
            self.db,
            "worker-a",
            status="running",
            current_job_id=job_b,
            current_job_type="ingest.process",
            lease_seconds=300,
            now=_after(40),
        )
        self.assertEqual(self._job(job_b)["lease_until"], _after(60))
        self.assertEqual(self._attempts(job_b)[-1]["lease_until"], _after(60))

    def test_heartbeat_thread_refreshes_lease_and_stops_without_further_writes(self):
        db_path = str(self.db_path)
        register_worker(self.db, "worker-a", now=STAMP)
        job_id = self._enqueue(path="inbox/thread.flac", size=1, mtime_ns=1)
        claim_next_job(self.db, "worker-a", lease_seconds=60, now=STAMP)
        heartbeat = HeartbeatThread(
            db_path,
            "worker-a",
            interval_seconds=0.05,
            lease_seconds=120,
        )
        self.assertTrue(heartbeat.daemon)
        self.addCleanup(lambda: heartbeat.stop() or heartbeat.join(timeout=2))
        heartbeat.set_current_job(job_id, "ingest.process")
        heartbeat.start()

        def wait_for(predicate, timeout=3.0):
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if predicate():
                    return True
                time.sleep(0.01)
            return predicate()

        def read_row():
            return self.db.conn.execute(
                "SELECT * FROM worker_heartbeats WHERE worker_id='worker-a'"
            ).fetchone()

        def refreshed():
            row = read_row()
            job = self._job(job_id)
            return (
                row["status"] == "running"
                and row["current_job_id"] == job_id
                and row["heartbeat_at"] != STAMP
                and job["lease_until"] != _after(60)
            )

        self.assertTrue(wait_for(refreshed))
        first_row = read_row()
        first_lease = self._job(job_id)["lease_until"]
        self.assertEqual(first_row["current_job_type"], "ingest.process")
        self.assertEqual(self._attempts(job_id)[-1]["lease_until"], first_lease)

        self.db.conn.execute(
            "UPDATE worker_heartbeats SET heartbeat_at=?, status='idle', current_job_id=NULL "
            "WHERE worker_id='worker-a'",
            (STAMP,),
        )
        self.db.conn.execute(
            "UPDATE jobs SET lease_until=? WHERE id=?",
            (_after(60), job_id),
        )
        self.db.conn.execute("UPDATE job_attempts SET lease_until=? WHERE job_id=?", (_after(60), job_id))
        self.db.conn.commit()
        self.assertTrue(wait_for(refreshed))

        heartbeat.stop()
        heartbeat.join(timeout=2)
        self.assertFalse(heartbeat.is_alive())
        self.db.conn.execute(
            "UPDATE worker_heartbeats SET heartbeat_at=? WHERE worker_id='worker-a'",
            (STAMP,),
        )
        self.db.conn.commit()
        time.sleep(0.2)
        self.assertEqual(read_row()["heartbeat_at"], STAMP)

    def test_record_move_intent_fences_ownership_and_records_safe_event(self):
        job_id = self._enqueue(path="inbox/intent.flac", size=1, mtime_ns=2)
        with self.assertRaises(RuntimeError):
            job_runtime.record_move_intent(
                self.db,
                job_id,
                "worker-a",
                {"step": "moving", "destination": "library/a.flac"},
                now=STAMP,
            )
        self.assertIsNone(self._job(job_id)["result_json"])
        self.assertEqual([event["event"] for event in self._events(job_id)], ["created"])
        with self.assertRaises(ValueError):
            job_runtime.record_move_intent(
                self.db,
                "job_missing",
                "worker-a",
                {"step": "moving", "destination": "library/a.flac"},
                now=STAMP,
            )
        claim_next_job(self.db, "worker-a", lease_seconds=60, now=STAMP)
        with self.assertRaises(RuntimeError):
            job_runtime.record_move_intent(
                self.db,
                job_id,
                "worker-b",
                {"step": "moving", "destination": "library/a.flac"},
                now=STAMP,
            )
        self.assertIsNone(self._job(job_id)["result_json"])
        events_before = self._events(job_id)
        intent = {
            "step": "moving",
            "source": "inbox/intent.flac",
            "destination": "library/a.flac",
            "kind": "library",
            "token": "secret-token",
            "payload": {"inbox_path": "inbox/intent.flac"},
            "unsafe": "/home/user/inbox/intent.flac",
        }
        returned = job_runtime.record_move_intent(
            self.db, job_id, "worker-a", intent, now=_after(5)
        )
        self.assertIsNone(returned)
        job = self._job(job_id)
        self.assertEqual(job["updated_at"], _after(5))
        stored = json.loads(job["result_json"])
        self.assertEqual(stored["step"], "moving")
        self.assertEqual(stored["source"], "inbox/intent.flac")
        self.assertEqual(stored["destination"], "library/a.flac")
        self.assertNotIn("token", stored)
        self.assertNotIn("payload", stored)
        self.assertNotIn("unsafe", stored)
        events = self._events(job_id)
        self.assertEqual(len(events), len(events_before) + 1)
        self.assertEqual(events[-1]["event"], "move_intent")
        self.assertEqual(
            (events[-1]["from_status"], events[-1]["to_status"]), ("running", "running")
        )
        self.assertEqual(json.loads(events[-1]["details_json"]), stored)
        self.assertNotIn("/home/user", events[-1]["details_json"])

    def test_requeue_job_immediately_clears_result_and_queues_without_delay(self):
        job_id = self._enqueue(path="inbox/requeue.flac", size=3, mtime_ns=4)
        claimed = claim_next_job(self.db, "worker-a", lease_seconds=60, now=STAMP)
        self.assertEqual(claimed["id"], job_id)
        job_runtime.record_move_intent(
            self.db,
            job_id,
            "worker-a",
            {
                "step": "moving",
                "source": "inbox/requeue.flac",
                "destination": "library/requeue.flac",
                "kind": "library",
            },
            now=STAMP,
        )
        rejected = job_runtime.requeue_job_immediately(
            self.db,
            job_id,
            "worker-b",
            "move_rolled_back",
            "Rolled back.",
            now=_after(5),
        )
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(rejected["current_status"], "running")
        self.assertIsNotNone(self._job(job_id)["result_json"])

        result = job_runtime.requeue_job_immediately(
            self.db,
            job_id,
            "worker-a",
            "move_rolled_back",
            "Ingest move /home/user/secret was rolled back.",
            now=_after(5),
        )
        self.assertEqual(result["status"], "queued")
        self.assertEqual(result["job_id"], job_id)
        job = self._job(job_id)
        self.assertEqual(job["status"], "queued")
        self.assertIsNone(job["result_json"])
        self.assertIsNone(job["next_run_at"])
        self.assertIsNone(job["lease_until"])
        self.assertIsNone(job["worker_id"])
        self.assertIsNone(job["finished_at"])
        self.assertEqual(job["error_code"], "move_rolled_back")
        self.assertNotIn("/home/user", job["error_summary"])
        self.assertEqual(job["attempt_count"], 1)
        attempts = self._attempts(job_id)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]["status"], "failed_retryable")
        self.assertEqual(attempts[0]["error_code"], "move_rolled_back")
        self.assertEqual(attempts[0]["finished_at"], _after(5))
        self.assertIsNone(attempts[0]["lease_until"])
        events = self._events(job_id)
        self.assertEqual(events[-1]["event"], "requeued")
        self.assertEqual(
            (events[-1]["from_status"], events[-1]["to_status"]), ("running", "queued")
        )
        audit = self._audits(job_id)[-1]
        self.assertEqual(audit["outcome"], "requeued")
        self.assertNotIn("/home/user", audit["safe_details_json"])

        repeated = job_runtime.requeue_job_immediately(
            self.db, job_id, "worker-a", "move_rolled_back", "Again.", now=_after(6)
        )
        self.assertEqual(repeated["status"], "rejected")
        self.assertEqual(repeated["current_status"], "queued")
        missing = job_runtime.requeue_job_immediately(
            self.db, "job_missing", "worker-a", "move_rolled_back", "Missing.", now=_after(6)
        )
        self.assertEqual(missing["status"], "rejected")
        self.assertIsNone(missing["current_status"])
        reclaimed = claim_next_job(self.db, "worker-b", lease_seconds=60, now=_after(5))
        self.assertEqual(reclaimed["id"], job_id)
        self.assertEqual(self._job(job_id)["attempt_count"], 2)
        self.assertEqual(self._attempts(job_id)[-1]["attempt_number"], 2)

    def test_startup_recovery_schedules_immediate_retry_due(self):
        job_id = self._enqueue(path="inbox/recover-now.flac", size=1, mtime_ns=1)
        claim_next_job(self.db, "worker-a", lease_seconds=600, now=STAMP)
        recovered = recover_expired_jobs(self.db, now=_after(10), startup=True)
        self.assertEqual([item["job_id"] for item in recovered], [job_id])
        job = self._job(job_id)
        self.assertEqual(job["status"], "failed_retryable")
        self.assertLessEqual(job["next_run_at"], _after(10))
        self.assertEqual(self._attempts(job_id)[-1]["status"], "interrupted")


if __name__ == "__main__":
    unittest.main()
