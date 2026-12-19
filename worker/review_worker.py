import errno
import json
import os
import shutil
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from catalog_core import now_iso, sha256_file

DEFAULT_INBOX = Path(os.environ.get("MUSIC_INBOX", "/music/inbox"))
DEFAULT_QUARANTINE = Path(os.environ.get("MUSIC_QUARANTINE", "/music/quarantine"))


def _parse_iso(value):
    return datetime.fromisoformat(value)


def _after(seconds, base=None):
    moment = _parse_iso(base) if base else datetime.now(timezone.utc)
    return (moment + timedelta(seconds=seconds)).isoformat(timespec="seconds")


def _job_dict(row):
    item = dict(row)
    item["payload"] = json.loads(item.pop("payload_json", "{}") or "{}")
    result_raw = item.pop("result_json", None)
    item["result"] = json.loads(result_raw) if result_raw else None
    return item


def _unique_destination(inbox_dir, source):
    inbox_dir.mkdir(parents=True, exist_ok=True)
    destination = inbox_dir / source.name
    if not destination.exists():
        return destination
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    index = 1
    destination = inbox_dir / f"{source.stem}.{stamp}{source.suffix}"
    while destination.exists():
        destination = inbox_dir / f"{source.stem}.{stamp}-{index}{source.suffix}"
        index += 1
    return destination


def _safe_move(source, destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(source, destination)
        return
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise
    temporary = destination.parent / f".{destination.name}.tmp-{uuid4().hex}"
    try:
        shutil.copy2(source, temporary)
        os.replace(temporary, destination)
        source.unlink()
    except Exception:
        if temporary.exists():
            temporary.unlink()
        raise


def _begin_immediate(db):
    if db.conn.in_transaction:
        db.conn.commit()
    db.conn.execute("BEGIN IMMEDIATE")


def _fail_job(db, job_id, worker_id, error_code, error_summary, action="review.apply", review_id=None):
    now = now_iso()
    notes = json.dumps({"error_code": error_code, "error_summary": error_summary}, ensure_ascii=False)
    try:
        _begin_immediate(db)
        job = db.conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if job is None or job["status"] not in ("running", "queued"):
            db.conn.rollback()
            return {"job_id": job_id, "status": "failed_terminal", "error_code": error_code, "error_summary": error_summary}
        from_status = job["status"]
        db.conn.execute(
            "UPDATE jobs SET status='failed_terminal', error_code=?, error_summary=?, "
            "finished_at=?, updated_at=? WHERE id=?",
            (error_code, error_summary, now, now, job_id),
        )
        attempt = db.conn.execute(
            "SELECT id FROM job_attempts WHERE job_id=? ORDER BY id DESC LIMIT 1",
            (job_id,),
        ).fetchone()
        if attempt is not None:
            db.conn.execute(
                "UPDATE job_attempts SET status='failed_terminal', error_code=?, error_summary=?, "
                "finished_at=? WHERE id=?",
                (error_code, error_summary, now, attempt["id"]),
            )
        db.conn.execute(
            "INSERT INTO job_events(job_id, event, from_status, to_status, details_json, created_at) "
            "VALUES(?, 'failed', ?, 'failed_terminal', ?, ?)",
            (job_id, from_status, notes, now),
        )
        db.conn.execute(
            "INSERT INTO audit_events(occurred_at, actor_type, actor_id, action, entity_type, entity_id, "
            "request_id, job_id, outcome, safe_details_json) VALUES(?, 'worker', ?, ?, 'review', ?, NULL, ?, "
            "'failed', ?)",
            (now, worker_id, action, str(review_id) if review_id is not None else job["entity_id"], job_id, notes),
        )
        db.conn.commit()
    except Exception:
        db.conn.rollback()
        raise
    return {"job_id": job_id, "status": "failed_terminal", "error_code": error_code, "error_summary": error_summary}


def claim_review_job(db, worker_id="worker-1", lease_seconds=300, now=None):
    current = now or now_iso()
    lease_until = _after(lease_seconds, base=current)
    try:
        _begin_immediate(db)
        row = db.conn.execute(
            "SELECT id FROM jobs WHERE type='review.apply' AND status='queued' "
            "AND (next_run_at IS NULL OR next_run_at <= ?) ORDER BY created_at, id LIMIT 1",
            (current,),
        ).fetchone()
        if row is None:
            db.conn.commit()
            return None
        job_id = row["id"]
        cursor = db.conn.execute(
            "UPDATE jobs SET status='running', worker_id=?, lease_until=?, "
            "attempt_count=attempt_count+1, started_at=COALESCE(started_at, ?), updated_at=? "
            "WHERE id=? AND status='queued'",
            (worker_id, lease_until, current, current, job_id),
        )
        if cursor.rowcount != 1:
            db.conn.rollback()
            return None
        job = db.conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        db.conn.execute(
            "INSERT INTO job_attempts(job_id, attempt_number, worker_id, status, started_at, lease_until) "
            "VALUES(?,?,?,'running',?,?)",
            (job_id, job["attempt_count"], worker_id, current, lease_until),
        )
        db.conn.execute(
            "INSERT INTO job_events(job_id, event, from_status, to_status, details_json, created_at) "
            "VALUES(?, 'claimed', 'queued', 'running', ?, ?)",
            (job_id, json.dumps({"worker_id": worker_id}, ensure_ascii=False), current),
        )
        db.conn.commit()
    except sqlite3.OperationalError:
        db.conn.rollback()
        raise
    return _job_dict(job)


def _resolve_source(review, quarantine_dir):
    raw = Path(review.get("quarantined_path") or "")
    if raw.is_absolute():
        return raw
    candidate = quarantine_dir / raw
    if candidate.exists():
        return candidate
    alternative = quarantine_dir / raw.name
    return alternative if alternative.exists() else candidate


def process_review_job(db, job_id, worker_id="worker-1", inbox_dir=None, quarantine_dir=None):
    inbox_dir = Path(inbox_dir) if inbox_dir is not None else DEFAULT_INBOX
    quarantine_dir = Path(quarantine_dir) if quarantine_dir is not None else DEFAULT_QUARANTINE
    job_row = db.conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if job_row is None:
        raise ValueError(f"job not found: {job_id}")
    job = _job_dict(job_row)
    if job["status"] != "running" or job.get("worker_id") != worker_id:
        return _fail_job(db, job_id, worker_id, "job_not_claimed", "Job must be claimed by this worker before processing.")
    payload = job["payload"]
    action = payload.get("action")
    review_id = payload.get("review_id")
    expected_revision = payload.get("expected_revision")
    if action not in {"approve", "reject", "requeue"} or not isinstance(review_id, int):
        return _fail_job(db, job_id, worker_id, "invalid_job_payload", "Job payload is missing a valid action or review_id.")
    review_row = db.conn.execute("SELECT * FROM review_queue WHERE id=?", (review_id,)).fetchone()
    if review_row is None:
        return _fail_job(db, job_id, worker_id, "review_not_found", f"Review {review_id} does not exist.", action, review_id)
    review = dict(review_row)
    if int(review["revision"]) != int(expected_revision):
        return _fail_job(
            db, job_id, worker_id, "stale_revision",
            f"Review revision is {review['revision']} but job expected {expected_revision}.",
            action, review_id,
        )
    allowed_statuses = {"pending"} if action in {"approve", "requeue"} else {"pending", "failed"}
    if review["status"] not in allowed_statuses:
        return _fail_job(
            db, job_id, worker_id, "review_state_conflict",
            f"Review status is {review['status']}; action {action} requires {sorted(allowed_statuses)}.",
            action, review_id,
        )
    metadata = payload.get("metadata") if action == "approve" else None
    if action == "approve":
        if not isinstance(metadata, dict) or not str(metadata.get("artist") or "").strip() or not str(metadata.get("title") or "").strip():
            return _fail_job(db, job_id, worker_id, "invalid_job_payload", "Approval metadata requires artist and title.", action, review_id)
    if action == "reject" and not str(payload.get("note") or "").strip():
        return _fail_job(db, job_id, worker_id, "invalid_job_payload", "Rejection requires a non-empty note.", action, review_id)

    digest = review.get("sha256")
    source = None
    destination = None
    if action in {"approve", "requeue"}:
        source = _resolve_source(review, quarantine_dir)
        if not source.is_file():
            return _fail_job(db, job_id, worker_id, "file_missing", f"Quarantined file not found: {source}.", action, review_id)
        if not digest:
            digest = sha256_file(source)
        destination = _unique_destination(inbox_dir, source)
    now = now_iso()
    new_revision = int(review["revision"]) + 1
    if action == "approve":
        new_status = "queued"
        resolution_note = f"metadata approved; inbox/{destination.name}"
    elif action == "requeue":
        new_status = "queued"
        resolution_note = f"requeued for automatic processing; inbox/{destination.name}"
    else:
        new_status = "rejected"
        resolution_note = str(payload.get("note")).strip()
    outcome = {"approve": "review_approved", "requeue": "review_requeued_auto", "reject": "review_rejected"}[action]
    moved = False
    try:
        _begin_immediate(db)
        current_review = db.conn.execute("SELECT * FROM review_queue WHERE id=?", (review_id,)).fetchone()
        if (
            current_review is None
            or int(current_review["revision"]) != int(review["revision"])
            or current_review["status"] != review["status"]
        ):
            db.conn.rollback()
            return _fail_job(db, job_id, worker_id, "stale_revision", "Review changed before the job could be applied.", action, review_id)
        cursor = db.conn.execute(
            "UPDATE review_queue SET status=?, revision=revision+1, resolution_note=?, "
            "resolved_at=CASE WHEN ? IS NOT NULL THEN ? ELSE resolved_at END "
            "WHERE id=? AND revision=? AND status=?",
            (
                new_status,
                resolution_note,
                now if action == "reject" else None,
                now if action == "reject" else None,
                review_id,
                review["revision"],
                review["status"],
            ),
        )
        if cursor.rowcount != 1:
            db.conn.rollback()
            return _fail_job(db, job_id, worker_id, "stale_revision", "Review changed before the job could be applied.", action, review_id)
        if action == "approve":
            db.conn.execute(
                "INSERT INTO manual_overrides(sha256, review_id, metadata_json, created_at, applied_at, applied_file_id) "
                "VALUES(?,?,?,?,NULL,NULL) ON CONFLICT(sha256) DO UPDATE SET "
                "review_id=excluded.review_id, metadata_json=excluded.metadata_json, "
                "created_at=excluded.created_at, applied_at=NULL, applied_file_id=NULL",
                (digest, review_id, json.dumps(metadata, ensure_ascii=False), now),
            )
        elif action == "requeue":
            db.conn.execute("DELETE FROM manual_overrides WHERE sha256=?", (digest,))
        history_note = metadata if action == "approve" else (payload.get("note") if action == "reject" else "requeued for automatic matching")
        db.conn.execute(
            "INSERT INTO import_history(inbox_path, quarantined_path, sha256, outcome, recording_id, "
            "file_id, review_id, note, created_at) VALUES(?,?,?,?,NULL,NULL,?,?,?)",
            (
                f"inbox/{destination.name}" if destination else review.get("inbox_path"),
                review.get("quarantined_path"),
                digest,
                outcome,
                review_id,
                json.dumps(history_note, ensure_ascii=False) if isinstance(history_note, dict) else str(history_note),
                now,
            ),
        )
        ingest_id = None
        if action in {"approve", "requeue"}:
            ingest_id = f"job_{uuid4().hex}"
            db.conn.execute(
                "INSERT INTO jobs(id, type, status, payload_json, review_id, entity_type, entity_id, "
                "created_at, updated_at) VALUES(?, 'ingest.process', 'queued', ?, ?, 'inbox', ?, ?, ?)",
                (
                    ingest_id,
                    json.dumps({"review_id": review_id, "inbox_path": destination.name, "source": "review.apply"}, ensure_ascii=False),
                    review_id,
                    destination.name,
                    now,
                    now,
                ),
            )
            db.conn.execute(
                "INSERT INTO job_events(job_id, event, from_status, to_status, details_json, created_at) "
                "VALUES(?, 'created', NULL, 'queued', ?, ?)",
                (ingest_id, json.dumps({"source": "review.apply"}, ensure_ascii=False), now),
            )
        result = {
            "review_id": review_id,
            "action": action,
            "status": new_status,
            "revision": new_revision,
            "inbox_path": f"inbox/{destination.name}" if destination else None,
            "ingest_job_id": ingest_id,
        }
        db.conn.execute(
            "UPDATE jobs SET status='succeeded', result_json=?, finished_at=?, updated_at=? WHERE id=?",
            (json.dumps(result, ensure_ascii=False), now, now, job_id),
        )
        attempt = db.conn.execute(
            "SELECT id FROM job_attempts WHERE job_id=? ORDER BY id DESC LIMIT 1",
            (job_id,),
        ).fetchone()
        if attempt is not None:
            db.conn.execute(
                "UPDATE job_attempts SET status='succeeded', finished_at=? WHERE id=?",
                (now, attempt["id"]),
            )
        db.conn.execute(
            "INSERT INTO job_events(job_id, event, from_status, to_status, details_json, created_at) "
            "VALUES(?, 'completed', 'running', 'succeeded', ?, ?)",
            (job_id, json.dumps(result, ensure_ascii=False), now),
        )
        audit_details = {
            "action": action,
            "review_id": review_id,
            "revision": new_revision,
            "review_status": new_status,
            "inbox_file": destination.name if destination else None,
            "ingest_job_id": ingest_id,
        }
        db.conn.execute(
            "INSERT INTO audit_events(occurred_at, actor_type, actor_id, action, entity_type, entity_id, "
            "request_id, job_id, outcome, safe_details_json) VALUES(?, 'worker', ?, ?, 'review', ?, NULL, ?, "
            "'succeeded', ?)",
            (now, worker_id, f"review.{action}", str(review_id), job_id, json.dumps(audit_details, ensure_ascii=False)),
        )
        if action in {"approve", "requeue"}:
            _safe_move(source, destination)
            moved = True
        db.conn.commit()
    except Exception as error:
        db.conn.rollback()
        if moved and destination is not None and source is not None:
            try:
                if destination.exists() and not source.exists():
                    _safe_move(destination, source)
            except OSError:
                pass
        return _fail_job(
            db, job_id, worker_id, "apply_failed",
            f"{type(error).__name__}: {error}"[:300], action, review_id,
        )
    return {"job_id": job_id, "status": "succeeded", "result": result}


def run_review_jobs(db, worker_id="worker-1", inbox_dir=None, quarantine_dir=None, max_jobs=100):
    results = []
    for _ in range(max_jobs):
        job = claim_review_job(db, worker_id=worker_id)
        if job is None:
            break
        results.append(process_review_job(
            db,
            job["id"],
            worker_id=worker_id,
            inbox_dir=inbox_dir,
            quarantine_dir=quarantine_dir,
        ))
    return results
