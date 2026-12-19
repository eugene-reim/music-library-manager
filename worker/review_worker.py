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


def _safe_json(raw, default):
    if raw is None or raw == "":
        return default
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default


def _job_dict(row):
    item = dict(row)
    item["payload"] = _safe_json(item.pop("payload_json", "{}"), {})
    item["result"] = _safe_json(item.pop("result_json", None), {})
    return item


def _logical_path(value, default_volume):
    if not value:
        return f"{default_volume}/"
    raw = str(value).replace("\\", "/")
    if raw.startswith(("inbox/", "library/", "quarantine/")):
        return raw
    parts = [part for part in raw.split("/") if part]
    for index, part in enumerate(parts):
        if part in {"inbox", "library", "quarantine"}:
            return "/".join(parts[index:])
    name = parts[-1] if parts else "file"
    return f"{default_volume}/{name}"


def _unique_destination(inbox_dir, source, review_id, job_id, reserved_names=None):
    inbox_dir.mkdir(parents=True, exist_ok=True)
    reserved_names = set(reserved_names or ())
    destination = inbox_dir / source.name
    if not destination.exists() and source.name not in reserved_names:
        return destination
    destination = inbox_dir / f"{source.stem}.review-{review_id}-{job_id[-8:]}{source.suffix}"
    if not destination.exists() and destination.name not in reserved_names:
        return destination
    index = 2
    while True:
        candidate = inbox_dir / f"{source.stem}.review-{review_id}-{job_id[-8:]}-{index}{source.suffix}"
        if not candidate.exists() and candidate.name not in reserved_names:
            return candidate
        index += 1


def _safe_move(source, destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(source, destination)
        try:
            source.unlink()
        except Exception:
            try:
                destination.unlink()
            except OSError:
                pass
            raise
        return
    except OSError as error:
        if error.errno == errno.EEXIST:
            raise
        if error.errno not in (errno.EXDEV, errno.EPERM, errno.EOPNOTSUPP):
            raise
    temporary = destination.parent / f".{destination.name}.tmp-{uuid4().hex}"
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as output, source.open("rb") as input_file:
            shutil.copyfileobj(input_file, output)
            output.flush()
            os.fsync(output.fileno())
        os.link(temporary, destination)
        temporary.unlink()
        try:
            source.unlink()
        except Exception:
            try:
                destination.unlink()
            except OSError:
                pass
            raise
    except Exception:
        if temporary.exists():
            temporary.unlink()
        raise


def _begin_immediate(db):
    if db.conn.in_transaction:
        db.conn.commit()
    db.conn.execute("BEGIN IMMEDIATE")


def _finish_job_success(db, job_id, now, result, worker_id, action, review_id, audit_details):
    db.conn.execute(
        "UPDATE jobs SET status='succeeded', result_json=?, finished_at=?, updated_at=?, "
        "lease_until=NULL WHERE id=?",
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
    db.conn.execute(
        "INSERT INTO audit_events(occurred_at, actor_type, actor_id, action, entity_type, entity_id, "
        "request_id, job_id, outcome, safe_details_json) VALUES(?, 'worker', ?, ?, 'review', ?, NULL, ?, "
        "'succeeded', ?)",
        (now, worker_id, f"review.{action}", str(review_id), job_id, json.dumps(audit_details, ensure_ascii=False)),
    )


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
            "finished_at=?, updated_at=?, lease_until=NULL WHERE id=?",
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
        audit_action = f"review.{action}" if action in {"approve", "reject", "requeue"} else action
        db.conn.execute(
            "INSERT INTO audit_events(occurred_at, actor_type, actor_id, action, entity_type, entity_id, "
            "request_id, job_id, outcome, safe_details_json) VALUES(?, 'worker', ?, ?, 'review', ?, NULL, ?, "
            "'failed', ?)",
            (now, worker_id, audit_action, str(review_id) if review_id is not None else job["entity_id"], job_id, notes),
        )
        db.conn.commit()
    except Exception:
        db.conn.rollback()
        raise
    return {"job_id": job_id, "status": "failed_terminal", "error_code": error_code, "error_summary": error_summary}


def _fail_claimed_review(db, job_id, worker_id, review_id, action, error_code, error_summary):
    now = now_iso()
    try:
        _begin_immediate(db)
        review_row = db.conn.execute("SELECT * FROM review_queue WHERE id=?", (review_id,)).fetchone()
        review = dict(review_row) if review_row is not None else None
        if review is not None and review["status"] in ("pending", "queued"):
            revision = int(review["revision"]) + 1
            db.conn.execute(
                "UPDATE review_queue SET status='failed', revision=?, resolution_note=? WHERE id=? AND revision=?",
                (revision, error_summary, review_id, review["revision"]),
            )
            db.conn.execute(
                "INSERT INTO import_history(inbox_path, quarantined_path, sha256, outcome, recording_id, "
                "file_id, review_id, note, created_at) VALUES(?,?,?,?,NULL,NULL,?,?,?)",
                (
                    _logical_path(review.get("inbox_path"), "inbox"),
                    _logical_path(review.get("quarantined_path"), "quarantine"),
                    review.get("sha256"),
                    "review_failed",
                    review_id,
                    json.dumps({"error_code": error_code, "error_summary": error_summary}, ensure_ascii=False),
                    now,
                ),
            )
        db.conn.commit()
    except Exception:
        db.conn.rollback()
        raise
    return _fail_job(db, job_id, worker_id, error_code, error_summary, action, review_id)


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
    return quarantine_dir / raw.name


def _validate_payload(payload):
    action = payload.get("action")
    review_id = payload.get("review_id")
    expected_revision = payload.get("expected_revision")
    if action not in {"approve", "reject", "requeue"} or not isinstance(review_id, int):
        return None, None, None, "Job payload is missing a valid action or review_id."
    try:
        expected_revision = int(expected_revision)
    except (TypeError, ValueError):
        return None, None, None, "Job payload expected_revision must be a positive integer."
    if expected_revision <= 0:
        return None, None, None, "Job payload expected_revision must be a positive integer."
    metadata = payload.get("metadata") if action == "approve" else None
    if action == "approve":
        if not isinstance(metadata, dict) or not str(metadata.get("artist") or "").strip() or not str(metadata.get("title") or "").strip():
            return None, None, None, "Approval metadata requires artist and title."
    if action == "reject" and not str(payload.get("note") or "").strip():
        return None, None, None, "Rejection requires a non-empty note."
    return action, review_id, expected_revision, None


def _finalize_reject(db, job_id, worker_id, review, payload, now):
    note = str(payload.get("note")).strip()
    revision = int(review["revision"]) + 1
    cursor = db.conn.execute(
        "UPDATE review_queue SET status='rejected', revision=?, resolution_note=?, resolved_at=? "
        "WHERE id=? AND revision=? AND status=?",
        (revision, note, now, review["id"], review["revision"], review["status"]),
    )
    if cursor.rowcount != 1:
        raise RuntimeError("review state changed")
    db.conn.execute(
        "INSERT INTO import_history(inbox_path, quarantined_path, sha256, outcome, recording_id, "
        "file_id, review_id, note, created_at) VALUES(?,?,?,?,NULL,NULL,?,?,?)",
        (
            _logical_path(review.get("inbox_path"), "inbox"),
            _logical_path(review.get("quarantined_path"), "quarantine"),
            review.get("sha256"),
            "review_rejected",
            review["id"],
            note,
            now,
        ),
    )
    result = {"review_id": review["id"], "action": "reject", "status": "rejected", "revision": revision, "inbox_path": None}
    _finish_job_success(
        db, job_id, now, result, worker_id, "reject", review["id"],
        {"action": "reject", "review_id": review["id"], "revision": revision, "review_status": "rejected"},
    )
    return result


def _finalize_move_result(
    db, job_id, worker_id, review, action, metadata, destination_name, revision, now, digest=None
):
    digest = digest or review.get("sha256")
    if action == "approve":
        db.conn.execute(
            "INSERT INTO manual_overrides(sha256, review_id, metadata_json, created_at, applied_at, applied_file_id) "
            "VALUES(?,?,?,?,NULL,NULL) ON CONFLICT(sha256) DO UPDATE SET "
            "review_id=excluded.review_id, metadata_json=excluded.metadata_json, "
            "created_at=excluded.created_at, applied_at=NULL, applied_file_id=NULL",
            (digest, review["id"], json.dumps(metadata, ensure_ascii=False), now),
        )
        resolution_note = f"metadata approved; inbox/{destination_name}"
        outcome = "review_approved"
    else:
        db.conn.execute("DELETE FROM manual_overrides WHERE sha256=?", (digest,))
        resolution_note = f"requeued for automatic processing; inbox/{destination_name}"
        outcome = "review_requeued_auto"
    db.conn.execute(
        "UPDATE review_queue SET status='queued', revision=?, resolution_note=? WHERE id=? AND revision=?",
        (revision, resolution_note, review["id"], review["revision"]),
    )
    history_note = metadata if action == "approve" else "requeued for automatic matching"
    db.conn.execute(
        "INSERT INTO import_history(inbox_path, quarantined_path, sha256, outcome, recording_id, "
        "file_id, review_id, note, created_at) VALUES(?,?,?,?,NULL,NULL,?,?,?)",
        (
            f"inbox/{destination_name}",
            _logical_path(review.get("quarantined_path"), "quarantine"),
            digest,
            outcome,
            review["id"],
            json.dumps(history_note, ensure_ascii=False) if isinstance(history_note, dict) else str(history_note),
            now,
        ),
    )
    ingest_id = f"job_{uuid4().hex}"
    db.conn.execute(
        "INSERT INTO jobs(id, type, status, payload_json, review_id, entity_type, entity_id, "
        "created_at, updated_at) VALUES(?, 'ingest.process', 'queued', ?, ?, 'inbox', ?, ?, ?)",
        (
            ingest_id,
            json.dumps({"review_id": review["id"], "inbox_path": f"inbox/{destination_name}", "source": "review.apply"}, ensure_ascii=False),
            review["id"],
            f"inbox/{destination_name}",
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
        "review_id": review["id"],
        "action": action,
        "status": "queued",
        "revision": revision,
        "inbox_path": f"inbox/{destination_name}",
        "ingest_job_id": ingest_id,
    }
    _finish_job_success(
        db, job_id, now, result, worker_id, action, review["id"],
        {
            "action": action,
            "review_id": review["id"],
            "revision": revision,
            "review_status": "queued",
            "inbox_file": destination_name,
            "ingest_job_id": ingest_id,
        },
    )
    return result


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
    action, review_id, expected_revision, payload_error = _validate_payload(payload)
    if payload_error:
        return _fail_job(db, job_id, worker_id, "invalid_job_payload", payload_error)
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
    allowed_statuses = {"pending", "failed"}
    if review["status"] not in allowed_statuses:
        return _fail_job(
            db, job_id, worker_id, "review_state_conflict",
            f"Review status is {review['status']}; action {action} requires {sorted(allowed_statuses)}.",
            action, review_id,
        )
    if action == "reject":
        try:
            _begin_immediate(db)
            current = db.conn.execute("SELECT * FROM review_queue WHERE id=?", (review_id,)).fetchone()
            if current is None or int(current["revision"]) != int(review["revision"]) or current["status"] != review["status"]:
                db.conn.rollback()
                return _fail_job(db, job_id, worker_id, "stale_revision", "Review changed before the job could be applied.", action, review_id)
            result = _finalize_reject(db, job_id, worker_id, review, payload, now_iso())
            db.conn.commit()
        except Exception:
            db.conn.rollback()
            return _fail_job(db, job_id, worker_id, "apply_failed", "Review rejection could not be stored.", action, review_id)
        return {"job_id": job_id, "status": "succeeded", "result": result}

    source = _resolve_source(review, quarantine_dir)
    if not source.is_file():
        summary = f"Quarantined file is missing for review {review_id}."
        _fail_claimed_review(db, job_id, worker_id, review_id, action, "file_missing", summary)
        return {"job_id": job_id, "status": "failed_terminal", "error_code": "file_missing", "error_summary": summary}
    metadata = payload.get("metadata") if action == "approve" else None
    digest = review.get("sha256") or sha256_file(source)
    destination = None
    phase_revision = int(review["revision"]) + 1
    try:
        _begin_immediate(db)
        current = db.conn.execute("SELECT * FROM review_queue WHERE id=?", (review_id,)).fetchone()
        if current is None or int(current["revision"]) != int(review["revision"]) or current["status"] != review["status"]:
            db.conn.rollback()
            return _fail_job(db, job_id, worker_id, "stale_revision", "Review changed before the job could be applied.", action, review_id)
        reserved_names = set()
        for other in db.conn.execute(
            "SELECT result_json FROM jobs WHERE type='review.apply' AND status='running' AND id<>?",
            (job_id,),
        ).fetchall():
            other_intent = _safe_json(other["result_json"], {})
            if other_intent.get("step") == "moving" and other_intent.get("destination"):
                reserved_names.add(other_intent["destination"])
        destination = _unique_destination(inbox_dir, source, review_id, job_id, reserved_names)
        intent = {
            "step": "moving",
            "review_id": review_id,
            "action": action,
            "revision": phase_revision,
            "destination": destination.name,
            "digest": digest,
        }
        cursor = db.conn.execute(
            "UPDATE review_queue SET status='queued', revision=?, resolution_note=? "
            "WHERE id=? AND revision=? AND status=?",
            (phase_revision, "applying review decision", review_id, review["revision"], review["status"]),
        )
        if cursor.rowcount != 1:
            db.conn.rollback()
            return _fail_job(db, job_id, worker_id, "stale_revision", "Review changed before the job could be applied.", action, review_id)
        db.conn.execute("UPDATE jobs SET result_json=?, updated_at=? WHERE id=?", (json.dumps(intent, ensure_ascii=False), now_iso(), job_id))
        db.conn.execute(
            "INSERT INTO job_events(job_id, event, from_status, to_status, details_json, created_at) "
            "VALUES(?, 'move_intent', 'running', 'running', ?, ?)",
            (job_id, json.dumps(intent, ensure_ascii=False), now_iso()),
        )
        db.conn.commit()
    except Exception:
        db.conn.rollback()
        return _fail_job(db, job_id, worker_id, "apply_failed", "Review state update failed.", action, review_id)
    try:
        _safe_move(source, destination)
    except Exception:
        summary = "Could not move the quarantined file into inbox; check file permissions and worker logs."
        _fail_claimed_review(db, job_id, worker_id, review_id, action, "move_failed", summary)
        return {"job_id": job_id, "status": "failed_terminal", "error_code": "move_failed", "error_summary": summary}
    try:
        _begin_immediate(db)
        updated_review = db.conn.execute("SELECT * FROM review_queue WHERE id=?", (review_id,)).fetchone()
        if updated_review is None or updated_review["status"] != "queued" or int(updated_review["revision"]) != phase_revision:
            db.conn.rollback()
            return {"job_id": job_id, "status": "failed_retryable", "error_code": "reconcile_required", "error_summary": "Review state changed during file move."}
        result = _finalize_move_result(
            db, job_id, worker_id, dict(updated_review), action, metadata, destination.name,
            phase_revision, now_iso(), digest=digest,
        )
        db.conn.commit()
    except Exception:
        db.conn.rollback()
        return {"job_id": job_id, "status": "failed_retryable", "error_code": "reconcile_required", "error_summary": "File moved; database finalization requires reconciliation."}
    return {"job_id": job_id, "status": "succeeded", "result": result}


def reconcile_review_jobs(db, inbox_dir=None, quarantine_dir=None):
    inbox_dir = Path(inbox_dir) if inbox_dir is not None else DEFAULT_INBOX
    quarantine_dir = Path(quarantine_dir) if quarantine_dir is not None else DEFAULT_QUARANTINE
    results = []
    jobs = db.conn.execute(
        "SELECT * FROM jobs WHERE type='review.apply' AND status='running' ORDER BY created_at, id"
    ).fetchall()
    for row in jobs:
        job = _job_dict(row)
        intent = job.get("result") or {}
        if intent.get("step") != "moving":
            continue
        action = job["payload"].get("action")
        review_id = job["payload"].get("review_id")
        destination_name = intent.get("destination")
        if action not in {"approve", "requeue"} or not review_id or not destination_name:
            results.append(_fail_job(db, job["id"], job.get("worker_id") or "worker", "invalid_job_payload", "Running job has invalid move intent.", "review.apply", review_id))
            continue
        review_row = db.conn.execute("SELECT * FROM review_queue WHERE id=?", (review_id,)).fetchone()
        if review_row is None:
            results.append(_fail_job(db, job["id"], job.get("worker_id") or "worker", "review_not_found", "Review not found during reconciliation.", action, review_id))
            continue
        review = dict(review_row)
        source = _resolve_source(review, quarantine_dir)
        destination = inbox_dir / destination_name
        if not destination.is_file():
            if source.is_file():
                try:
                    _safe_move(source, destination)
                except Exception:
                    results.append(_fail_claimed_review(db, job["id"], job.get("worker_id") or "worker", review_id, action, "move_failed", "Could not complete file move during reconciliation."))
                    continue
            else:
                results.append(_fail_claimed_review(db, job["id"], job.get("worker_id") or "worker", review_id, action, "file_missing", "File missing during reconciliation."))
                continue
        try:
            _begin_immediate(db)
            current_review = db.conn.execute("SELECT * FROM review_queue WHERE id=?", (review_id,)).fetchone()
            if current_review is None or current_review["status"] != "queued":
                db.conn.rollback()
                results.append(_fail_job(db, job["id"], job.get("worker_id") or "worker", "review_state_conflict", "Review state conflict during reconciliation.", action, review_id))
                continue
            reconcile_digest = intent.get("digest") or current_review["sha256"]
            if not reconcile_digest:
                reconcile_digest = sha256_file(destination if destination.is_file() else source)
            result = _finalize_move_result(
                db,
                job["id"],
                job.get("worker_id") or "worker",
                dict(current_review),
                action,
                job["payload"].get("metadata"),
                destination_name,
                int(current_review["revision"]),
                now_iso(),
                digest=reconcile_digest,
            )
            db.conn.commit()
            results.append({"job_id": job["id"], "status": "succeeded", "result": result})
        except Exception:
            db.conn.rollback()
            results.append({"job_id": job["id"], "status": "failed_retryable", "error_code": "reconcile_required"})
    return results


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
