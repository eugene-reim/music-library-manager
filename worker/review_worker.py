import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from catalog_core import now_iso, sha256_file
from file_ops import safe_move
from job_runtime import (
    calculate_retry_delay,
    claim_next_job,
    fail_job,
    finish_job_success,
    insert_ingest_job,
    policy_for,
)

DEFAULT_INBOX = Path(os.environ.get("MUSIC_INBOX", "/music/inbox"))
DEFAULT_QUARANTINE = Path(os.environ.get("MUSIC_QUARANTINE", "/music/quarantine"))


def _parse_iso(value):
    moment = datetime.fromisoformat(str(value))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment


def _after(seconds, base=None):
    moment = _parse_iso(base) if base else datetime.now(timezone.utc)
    return (moment + timedelta(seconds=seconds)).isoformat(timespec="seconds")


def _timestamp_due(value, current):
    if not value:
        return True
    try:
        moment = _parse_iso(value)
        current_moment = _parse_iso(current)
    except (TypeError, ValueError):
        return str(value) <= str(current)
    return moment <= current_moment


def _reconcile_due(job, current):
    if job["status"] == "running":
        lease = job.get("lease_until")
        if not lease:
            return True
        return _timestamp_due(lease, current)
    if job["status"] == "failed_retryable":
        return _timestamp_due(job.get("next_run_at"), current)
    return False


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


def _begin_immediate(db):
    if db.conn.in_transaction:
        db.conn.commit()
    db.conn.execute("BEGIN IMMEDIATE")


REVIEW_ACTIONS = ("approve", "reject", "requeue")


def _is_review_action(action):
    return isinstance(action, str) and action in REVIEW_ACTIONS


def _audit_action(action):
    if _is_review_action(action):
        return f"review.{action}"
    return "review.apply"


def _review_audit(action, review_id, audit_details=None):
    audit = {
        "action": _audit_action(action),
        "entity_type": "review",
    }
    if review_id is not None:
        audit["entity_id"] = str(review_id)
    if audit_details is not None:
        audit["safe_details"] = audit_details
    return audit


def _finish_job_success(db, job_id, now, result, worker_id, action, review_id, audit_details):
    return finish_job_success(
        db,
        job_id,
        worker_id,
        result,
        now=now,
        audit=_review_audit(action, review_id, audit_details),
    )


def _finish_failed_retryable_success(
    db, job_id, worker_id, result, now, action, review_id, audit_details
):
    result_json = json.dumps(result, ensure_ascii=False)
    cursor = db.conn.execute(
        "UPDATE jobs SET status='succeeded', result_json=?, finished_at=?, updated_at=?, "
        "lease_until=NULL, next_run_at=NULL, error_code=NULL, error_summary=NULL "
        "WHERE id=? AND status='failed_retryable' AND worker_id=?",
        (result_json, now, now, job_id, worker_id),
    )
    if cursor.rowcount != 1:
        current = db.conn.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
        return {
            "job_id": job_id,
            "status": "rejected",
            "current_status": current["status"] if current is not None else None,
            "error_code": "job_not_owned",
            "result": {},
        }
    attempt = db.conn.execute(
        "SELECT id FROM job_attempts WHERE job_id=? ORDER BY id DESC LIMIT 1",
        (job_id,),
    ).fetchone()
    if attempt is not None:
        db.conn.execute(
            "UPDATE job_attempts SET status='succeeded', error_code=NULL, error_summary=NULL, "
            "finished_at=?, lease_until=NULL WHERE id=?",
            (now, attempt["id"]),
        )
    db.conn.execute(
        "INSERT INTO job_events(job_id, event, from_status, to_status, details_json, created_at) "
        "VALUES(?, 'completed', 'failed_retryable', 'succeeded', ?, ?)",
        (job_id, result_json, now),
    )
    db.conn.execute(
        "INSERT INTO audit_events(occurred_at, actor_type, actor_id, action, entity_type, entity_id, "
        "request_id, job_id, outcome, safe_details_json) VALUES(?, 'worker', ?, ?, 'review', ?, NULL, ?, "
        "'succeeded', ?)",
        (
            now,
            worker_id,
            _audit_action(action),
            str(review_id) if review_id is not None else None,
            job_id,
            json.dumps(audit_details or {}, ensure_ascii=False),
        ),
    )
    db.conn.execute(
        "UPDATE worker_heartbeats SET last_success_job_id=?, last_success_job_type=?, "
        "last_success_at=?, updated_at=? WHERE worker_id=?",
        (job_id, "review.apply", now, now, worker_id),
    )
    return {"job_id": job_id, "status": "succeeded", "result": result}


def _fail_job(
    db,
    job_id,
    worker_id,
    error_code,
    error_summary,
    action="review.apply",
    review_id=None,
    *,
    retryable=False,
    retry_after=None,
    terminal_callback=None,
    now=None,
):
    return fail_job(
        db,
        job_id,
        worker_id,
        error_code,
        error_summary,
        retryable=retryable,
        retry_after=retry_after,
        now=now,
        audit=_review_audit(action, review_id),
        terminal_callback=terminal_callback,
    )


def _mark_review_failed(db, review_id, error_code, error_summary, now):
    review_row = db.conn.execute("SELECT * FROM review_queue WHERE id=?", (review_id,)).fetchone()
    review = dict(review_row) if review_row is not None else None
    if review is None or review["status"] not in ("pending", "queued"):
        return
    revision = int(review["revision"]) + 1
    cursor = db.conn.execute(
        "UPDATE review_queue SET status='failed', revision=?, resolution_note=? "
        "WHERE id=? AND revision=? AND status=?",
        (revision, error_summary, review_id, review["revision"], review["status"]),
    )
    if cursor.rowcount != 1:
        return
    db.conn.execute(
        "INSERT INTO import_history(inbox_path, quarantined_path, sha256, outcome, recording_id, "
        "file_id, review_id, note, created_at) VALUES(?,?,?,?,NULL,NULL,?,?,?)",
        (
            _logical_path(review.get("inbox_path"), "inbox"),
            _logical_path(review.get("quarantined_path"), "quarantine"),
            review.get("sha256"),
            "review_failed",
            review_id,
            json.dumps(
                {"error_code": error_code, "error_summary": error_summary},
                ensure_ascii=False,
            ),
            now,
        ),
    )


def _review_failed_callback(db, review_id, error_code, error_summary, now):
    def mark_failed():
        _mark_review_failed(db, review_id, error_code, error_summary, now)

    return mark_failed


def _fail_claimed_review(
    db,
    job_id,
    worker_id,
    review_id,
    action,
    error_code,
    error_summary,
    *,
    retryable=False,
    retry_after=None,
    now=None,
):
    stamp = now or now_iso()
    return _fail_job(
        db,
        job_id,
        worker_id,
        error_code,
        error_summary,
        action,
        review_id,
        retryable=retryable,
        retry_after=retry_after,
        terminal_callback=_review_failed_callback(
            db, review_id, error_code, error_summary, stamp
        ),
        now=stamp,
    )


def claim_review_job(db, worker_id="worker-1", lease_seconds=300, now=None):
    return claim_next_job(
        db,
        worker_id,
        job_types=("review.apply",),
        lease_seconds=lease_seconds,
        now=now,
    )


def _resolve_source(review, quarantine_dir):
    raw = Path(review.get("quarantined_path") or "")
    if raw.is_absolute():
        return raw
    candidate = quarantine_dir / raw
    if candidate.exists():
        return candidate
    return quarantine_dir / raw.name


def _reserved_review_destinations(db, job_id):
    reserved = set()
    for other in db.conn.execute(
        "SELECT result_json FROM jobs WHERE type='review.apply' "
        "AND status IN ('running', 'failed_retryable') AND id<>?",
        (job_id,),
    ).fetchall():
        other_intent = _safe_json(other["result_json"], {})
        if other_intent.get("step") == "moving" and other_intent.get("destination"):
            reserved.add(other_intent["destination"])
    return reserved


def _validate_payload(payload):
    action = payload.get("action")
    review_id = payload.get("review_id")
    expected_revision = payload.get("expected_revision")
    if not _is_review_action(action) or not isinstance(review_id, int):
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
    settlement = _finish_job_success(
        db, job_id, now, result, worker_id, "reject", review["id"],
        {"action": "reject", "review_id": review["id"], "revision": revision, "review_status": "rejected"},
    )
    if settlement.get("status") != "succeeded":
        raise RuntimeError("job settlement rejected")
    return result


def _finalize_move_result(
    db,
    job_id,
    worker_id,
    review,
    action,
    metadata,
    destination_name,
    revision,
    now,
    digest=None,
    destination_path=None,
    from_status="running",
):
    digest = digest or review.get("sha256")
    if destination_path is None:
        raise ValueError("destination path is required to create the ingest job")
    destination_stat = Path(destination_path).stat()
    logical_inbox = f"inbox/{destination_name}"
    if action == "approve":
        db.conn.execute(
            "INSERT INTO manual_overrides(sha256, review_id, metadata_json, created_at, applied_at, applied_file_id) "
            "VALUES(?,?,?,?,NULL,NULL) ON CONFLICT(sha256) DO UPDATE SET "
            "review_id=excluded.review_id, metadata_json=excluded.metadata_json, "
            "created_at=excluded.created_at, applied_at=NULL, applied_file_id=NULL",
            (digest, review["id"], json.dumps(metadata, ensure_ascii=False), now),
        )
        resolution_note = f"metadata approved; {logical_inbox}"
        outcome = "review_approved"
    else:
        db.conn.execute("DELETE FROM manual_overrides WHERE sha256=?", (digest,))
        resolution_note = f"requeued for automatic processing; {logical_inbox}"
        outcome = "review_requeued_auto"
    cursor = db.conn.execute(
        "UPDATE review_queue SET status='queued', revision=?, resolution_note=? WHERE id=? AND revision=?",
        (revision, resolution_note, review["id"], review["revision"]),
    )
    if cursor.rowcount != 1:
        raise RuntimeError("review state changed")
    history_note = metadata if action == "approve" else "requeued for automatic matching"
    db.conn.execute(
        "INSERT INTO import_history(inbox_path, quarantined_path, sha256, outcome, recording_id, "
        "file_id, review_id, note, created_at) VALUES(?,?,?,?,NULL,NULL,?,?,?)",
        (
            logical_inbox,
            _logical_path(review.get("quarantined_path"), "quarantine"),
            digest,
            outcome,
            review["id"],
            json.dumps(history_note, ensure_ascii=False) if isinstance(history_note, dict) else str(history_note),
            now,
        ),
    )
    ingest_id = insert_ingest_job(
        db,
        inbox_path=logical_inbox,
        size=destination_stat.st_size,
        mtime_ns=destination_stat.st_mtime_ns,
        review_id=review["id"],
        source="review.apply",
        now=now,
    )
    result = {
        "review_id": review["id"],
        "action": action,
        "status": "queued",
        "revision": revision,
        "inbox_path": logical_inbox,
        "ingest_job_id": ingest_id,
    }
    audit_details = {
        "action": action,
        "review_id": review["id"],
        "revision": revision,
        "review_status": "queued",
        "inbox_file": destination_name,
        "ingest_job_id": ingest_id,
    }
    if from_status == "failed_retryable":
        settlement = _finish_failed_retryable_success(
            db, job_id, worker_id, result, now, action, review["id"], audit_details
        )
    else:
        settlement = _finish_job_success(
            db, job_id, now, result, worker_id, action, review["id"], audit_details
        )
    if settlement.get("status") != "succeeded":
        raise RuntimeError("job settlement rejected")
    return result


def process_review_job(
    db,
    job_id,
    worker_id="worker-1",
    inbox_dir=None,
    quarantine_dir=None,
    *,
    now=None,
):
    inbox_dir = Path(inbox_dir) if inbox_dir is not None else DEFAULT_INBOX
    quarantine_dir = Path(quarantine_dir) if quarantine_dir is not None else DEFAULT_QUARANTINE
    current = now or now_iso()
    job_row = db.conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if job_row is None:
        raise ValueError(f"job not found: {job_id}")
    job = _job_dict(job_row)
    if job["status"] != "running" or job.get("worker_id") != worker_id:
        summary = "Job must be claimed by this worker before processing."
        response = _fail_job(db, job_id, worker_id, "job_not_claimed", summary, now=current)
        if response.get("status") == "rejected":
            return {
                "job_id": job_id,
                "status": "failed_terminal",
                "error_code": "job_not_claimed",
                "error_summary": summary,
            }
        return response
    payload = job["payload"]
    action, review_id, expected_revision, payload_error = _validate_payload(payload)
    if payload_error:
        return _fail_job(
            db, job_id, worker_id, "invalid_job_payload", payload_error, now=current
        )
    review_row = db.conn.execute("SELECT * FROM review_queue WHERE id=?", (review_id,)).fetchone()
    if review_row is None:
        return _fail_job(
            db, job_id, worker_id, "review_not_found",
            f"Review {review_id} does not exist.", action, review_id, now=current,
        )
    review = dict(review_row)
    if review.get("review_kind", "file") != "file":
        return _fail_job(
            db,
            job_id,
            worker_id,
            "review_kind_not_supported",
            "Only file reviews can be applied by review.apply.",
            action,
            review_id,
            now=current,
        )
    if int(review["revision"]) != int(expected_revision):
        return _fail_job(
            db, job_id, worker_id, "stale_revision",
            f"Review revision is {review['revision']} but job expected {expected_revision}.",
            action, review_id, now=current,
        )
    allowed_statuses = {"pending", "failed"}
    if review["status"] not in allowed_statuses:
        return _fail_job(
            db, job_id, worker_id, "review_state_conflict",
            f"Review status is {review['status']}; action {action} requires {sorted(allowed_statuses)}.",
            action, review_id, now=current,
        )
    if action == "reject":
        try:
            _begin_immediate(db)
            current_review = db.conn.execute("SELECT * FROM review_queue WHERE id=?", (review_id,)).fetchone()
            if current_review is None or int(current_review["revision"]) != int(review["revision"]) or current_review["status"] != review["status"]:
                db.conn.rollback()
                return _fail_job(
                    db, job_id, worker_id, "stale_revision",
                    "Review changed before the job could be applied.",
                    action, review_id, now=current,
                )
            result = _finalize_reject(db, job_id, worker_id, review, payload, current)
            db.conn.commit()
        except Exception:
            db.conn.rollback()
            return _fail_claimed_review(
                db, job_id, worker_id, review_id, action, "apply_failed",
                "Review rejection could not be stored.", retryable=True, now=current,
            )
        return {"job_id": job_id, "status": "succeeded", "result": result}

    source = _resolve_source(review, quarantine_dir)
    if not source.is_file():
        summary = f"Quarantined file is missing for review {review_id}."
        return _fail_claimed_review(
            db, job_id, worker_id, review_id, action, "file_missing", summary,
            retryable=False, now=current,
        )
    metadata = payload.get("metadata") if action == "approve" else None
    digest = review.get("sha256") or sha256_file(source)
    destination = None
    phase_revision = int(review["revision"]) + 1
    try:
        _begin_immediate(db)
        current_review = db.conn.execute("SELECT * FROM review_queue WHERE id=?", (review_id,)).fetchone()
        if current_review is None or int(current_review["revision"]) != int(review["revision"]) or current_review["status"] != review["status"]:
            db.conn.rollback()
            return _fail_job(
                db, job_id, worker_id, "stale_revision",
                "Review changed before the job could be applied.",
                action, review_id, now=current,
            )
        reserved_names = _reserved_review_destinations(db, job_id)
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
            return _fail_job(
                db, job_id, worker_id, "stale_revision",
                "Review changed before the job could be applied.",
                action, review_id, now=current,
            )
        intent_json = json.dumps(intent, ensure_ascii=False)
        job_cursor = db.conn.execute(
            "UPDATE jobs SET result_json=?, updated_at=? WHERE id=? AND status='running' AND worker_id=?",
            (intent_json, current, job_id, worker_id),
        )
        if job_cursor.rowcount != 1:
            db.conn.rollback()
            summary = "Job must be claimed by this worker before processing."
            response = _fail_job(
                db, job_id, worker_id, "job_not_claimed", summary, action, review_id, now=current
            )
            if response.get("status") == "rejected":
                return {
                    "job_id": job_id,
                    "status": "failed_terminal",
                    "error_code": "job_not_claimed",
                    "error_summary": summary,
                }
            return response
        db.conn.execute(
            "INSERT INTO job_events(job_id, event, from_status, to_status, details_json, created_at) "
            "VALUES(?, 'move_intent', 'running', 'running', ?, ?)",
            (job_id, intent_json, current),
        )
        db.conn.commit()
    except Exception:
        db.conn.rollback()
        return _fail_claimed_review(
            db, job_id, worker_id, review_id, action, "apply_failed",
            "Review state update failed.", retryable=True, now=current,
        )
    try:
        safe_move(source, destination)
    except Exception:
        summary = "Could not move the quarantined file into inbox; check file permissions and worker logs."
        return _fail_claimed_review(
            db, job_id, worker_id, review_id, action, "move_failed", summary,
            retryable=True, now=current,
        )
    try:
        _begin_immediate(db)
        updated_review = db.conn.execute("SELECT * FROM review_queue WHERE id=?", (review_id,)).fetchone()
        if updated_review is None or updated_review["status"] != "queued" or int(updated_review["revision"]) != phase_revision:
            db.conn.rollback()
            return _fail_claimed_review(
                db, job_id, worker_id, review_id, action, "reconcile_required",
                "Review state changed during file move.", retryable=True, now=current,
            )
        result = _finalize_move_result(
            db, job_id, worker_id, dict(updated_review), action, metadata,
            destination.name, phase_revision, current, digest=digest,
            destination_path=destination,
        )
        db.conn.commit()
    except Exception:
        db.conn.rollback()
        return _fail_claimed_review(
            db, job_id, worker_id, review_id, action, "reconcile_required",
            "File moved; database finalization requires reconciliation.",
            retryable=True, now=current,
        )
    return {"job_id": job_id, "status": "succeeded", "result": result}


def _fail_failed_retryable(
    db,
    job,
    code,
    summary,
    action,
    review_id,
    *,
    retryable,
    now,
    terminal_callback=None,
):
    stamp = now or now_iso()
    worker_id = job.get("worker_id") or "worker"
    policy = policy_for("review.apply")
    try:
        _begin_immediate(db)
        row = db.conn.execute("SELECT * FROM jobs WHERE id=?", (job["id"],)).fetchone()
        if row is None or row["status"] != "failed_retryable":
            current_status = row["status"] if row is not None else None
            db.conn.rollback()
            return {
                "job_id": job["id"],
                "status": "rejected",
                "current_status": current_status,
                "error_code": code,
                "error_summary": summary,
            }
        current_job = dict(row)
        worker_id = current_job.get("worker_id") or worker_id
        try:
            max_attempts = int(current_job.get("max_attempts"))
        except (TypeError, ValueError):
            max_attempts = policy.max_attempts
        if max_attempts <= 0:
            max_attempts = policy.max_attempts
        previous_attempt_count = int(current_job.get("attempt_count") or 0)
        attempt_count = previous_attempt_count + 1
        will_retry = bool(retryable) and attempt_count < max_attempts
        if will_retry:
            delay = calculate_retry_delay(attempt_count, policy)
            next_run_at = _after(delay, base=stamp)
            target_status = "failed_retryable"
            event_name = "retry_scheduled"
            details = {
                "error_code": code,
                "error_summary": summary,
                "attempt_count": attempt_count,
                "max_attempts": max_attempts,
                "next_run_at": next_run_at,
                "retryable": True,
            }
            cursor = db.conn.execute(
                "UPDATE jobs SET status='failed_retryable', attempt_count=?, error_code=?, "
                "error_summary=?, next_run_at=?, finished_at=NULL, lease_until=NULL, updated_at=? "
                "WHERE id=? AND status='failed_retryable' AND attempt_count=?",
                (
                    attempt_count,
                    code,
                    summary,
                    next_run_at,
                    stamp,
                    current_job["id"],
                    previous_attempt_count,
                ),
            )
        else:
            next_run_at = None
            target_status = "failed_terminal"
            event_name = "failed"
            details = {
                "error_code": code,
                "error_summary": summary,
                "attempt_count": attempt_count,
                "max_attempts": max_attempts,
            }
            cursor = db.conn.execute(
                "UPDATE jobs SET status='failed_terminal', attempt_count=?, error_code=?, "
                "error_summary=?, next_run_at=NULL, finished_at=?, lease_until=NULL, "
                "updated_at=?, result_json=NULL "
                "WHERE id=? AND status='failed_retryable' AND attempt_count=?",
                (
                    attempt_count,
                    code,
                    summary,
                    stamp,
                    stamp,
                    current_job["id"],
                    previous_attempt_count,
                ),
            )
        if cursor.rowcount != 1:
            current = db.conn.execute("SELECT status FROM jobs WHERE id=?", (current_job["id"],)).fetchone()
            current_status = current["status"] if current is not None else None
            db.conn.rollback()
            return {
                "job_id": current_job["id"],
                "status": "rejected",
                "current_status": current_status,
                "error_code": code,
                "error_summary": summary,
            }
        db.conn.execute(
            "INSERT INTO job_attempts(job_id, attempt_number, worker_id, status, error_code, "
            "error_summary, started_at, finished_at, lease_until) "
            "VALUES(?,?,?,?,?,?,?,?,NULL)",
            (
                current_job["id"],
                attempt_count,
                current_job.get("worker_id") or worker_id,
                target_status,
                code,
                summary,
                stamp,
                stamp,
            ),
        )
        db.conn.execute(
            "INSERT INTO job_events(job_id, event, from_status, to_status, details_json, created_at) "
            "VALUES(?, ?, 'failed_retryable', ?, ?, ?)",
            (
                current_job["id"],
                event_name,
                target_status,
                json.dumps(details, ensure_ascii=False),
                stamp,
            ),
        )
        db.conn.execute(
            "INSERT INTO audit_events(occurred_at, actor_type, actor_id, action, entity_type, entity_id, "
            "request_id, job_id, outcome, safe_details_json) VALUES(?, 'worker', ?, ?, 'review', ?, NULL, ?, "
            "'failed', ?)",
            (
                stamp,
                worker_id,
                _audit_action(action),
                str(review_id) if review_id is not None else current_job.get("entity_id"),
                current_job["id"],
                json.dumps(details, ensure_ascii=False),
            ),
        )
        db.conn.execute(
            "UPDATE worker_heartbeats SET last_error_code=?, last_error_summary=?, updated_at=? "
            "WHERE worker_id=?",
            (code, summary, stamp, worker_id),
        )
        if not will_retry and terminal_callback is not None:
            terminal_callback()
        db.conn.commit()
    except Exception:
        db.conn.rollback()
        raise
    response = {
        "job_id": current_job["id"],
        "status": target_status,
        "error_code": code,
        "error_summary": summary,
    }
    if next_run_at is not None:
        response["next_run_at"] = next_run_at
    return response


def _fail_reconciled_review(
    db,
    job,
    code,
    summary,
    action,
    review_id,
    *,
    retryable,
    now,
    terminal_callback=None,
):
    if job["status"] == "running":
        return _fail_job(
            db,
            job["id"],
            job.get("worker_id") or "worker",
            code,
            summary,
            action,
            review_id,
            retryable=retryable,
            now=now,
            terminal_callback=terminal_callback,
        )
    if job["status"] == "failed_retryable":
        return _fail_failed_retryable(
            db,
            job,
            code,
            summary,
            action,
            review_id,
            retryable=retryable,
            now=now,
            terminal_callback=terminal_callback,
        )
    return {
        "job_id": job["id"],
        "status": "rejected",
        "current_status": job.get("status"),
        "error_code": code,
        "error_summary": summary,
    }


def reconcile_review_jobs(
    db, inbox_dir=None, quarantine_dir=None, *, now=None, only_due=False
):
    inbox_dir = Path(inbox_dir) if inbox_dir is not None else DEFAULT_INBOX
    quarantine_dir = Path(quarantine_dir) if quarantine_dir is not None else DEFAULT_QUARANTINE
    current = now or now_iso()
    results = []
    jobs = db.conn.execute(
        "SELECT * FROM jobs WHERE type='review.apply' "
        "AND status IN ('running', 'failed_retryable') ORDER BY created_at, id"
    ).fetchall()
    for row in jobs:
        job = _job_dict(row)
        intent = job.get("result") or {}
        if not isinstance(intent, dict) or intent.get("step") != "moving":
            continue
        if only_due and not _reconcile_due(job, current):
            continue
        payload = job.get("payload") if isinstance(job.get("payload"), dict) else {}
        action = payload.get("action")
        review_id = payload.get("review_id")
        action_valid = _is_review_action(action)
        review_id_valid = isinstance(review_id, int) and not isinstance(review_id, bool)
        destination_name = intent.get("destination")
        if (
            not isinstance(action, str)
            or action not in {"approve", "requeue"}
            or not review_id_valid
            or not isinstance(destination_name, str)
            or not destination_name
            or Path(destination_name).name != destination_name
            or destination_name in {".", ".."}
        ):
            summary = "Running job has invalid move intent."
            terminal_callback = None
            if action_valid and review_id_valid:
                terminal_callback = _review_failed_callback(
                    db, review_id, "invalid_job_payload", summary, current
                )
            results.append(
                _fail_reconciled_review(
                    db,
                    job,
                    "invalid_job_payload",
                    summary,
                    action if action_valid else "review.apply",
                    review_id if review_id_valid else None,
                    retryable=False,
                    now=current,
                    terminal_callback=terminal_callback,
                )
            )
            continue
        review_row = db.conn.execute("SELECT * FROM review_queue WHERE id=?", (review_id,)).fetchone()
        if review_row is None:
            summary = "Review not found during reconciliation."
            results.append(
                _fail_reconciled_review(
                    db,
                    job,
                    "review_not_found",
                    summary,
                    action,
                    review_id,
                    retryable=False,
                    now=current,
                    terminal_callback=_review_failed_callback(
                        db, review_id, "review_not_found", summary, current
                    ),
                )
            )
            continue
        review = dict(review_row)
        source = _resolve_source(review, quarantine_dir)
        destination = inbox_dir / destination_name
        source_exists = source.is_file()
        destination_exists = destination.is_file()
        if source_exists and destination_exists:
            reserved_names = _reserved_review_destinations(db, job["id"])
            fresh_destination = _unique_destination(
                inbox_dir, source, review_id, job["id"], reserved_names
            )
            updated_intent = dict(intent)
            updated_intent["destination"] = fresh_destination.name
            try:
                _begin_immediate(db)
                current_job_row = db.conn.execute(
                    "SELECT * FROM jobs WHERE id=?", (job["id"],)
                ).fetchone()
                if (
                    current_job_row is None
                    or current_job_row["status"] != job["status"]
                ):
                    db.conn.rollback()
                    results.append(
                        _fail_reconciled_review(
                            db,
                            job,
                            "reconcile_required",
                            "Job state changed during reconciliation.",
                            action,
                            review_id,
                            retryable=True,
                            now=current,
                            terminal_callback=_review_failed_callback(
                                db,
                                review_id,
                                "reconcile_required",
                                "Job state changed during reconciliation.",
                                current,
                            ),
                        )
                    )
                    continue
                updated_intent_json = json.dumps(updated_intent, ensure_ascii=False)
                cursor = db.conn.execute(
                    "UPDATE jobs SET result_json=?, updated_at=? "
                    "WHERE id=? AND status=?",
                    (updated_intent_json, current, job["id"], job["status"]),
                )
                if cursor.rowcount != 1:
                    db.conn.rollback()
                    summary = "Job state changed during reconciliation."
                    results.append(
                        _fail_reconciled_review(
                            db,
                            job,
                            "reconcile_required",
                            summary,
                            action,
                            review_id,
                            retryable=True,
                            now=current,
                            terminal_callback=_review_failed_callback(
                                db, review_id, "reconcile_required", summary, current
                            ),
                        )
                    )
                    continue
                db.conn.execute(
                    "INSERT INTO job_events(job_id, event, from_status, to_status, "
                    "details_json, created_at) VALUES(?, 'move_intent', ?, ?, ?, ?)",
                    (
                        job["id"],
                        job["status"],
                        job["status"],
                        updated_intent_json,
                        current,
                    ),
                )
                db.conn.commit()
            except Exception:
                db.conn.rollback()
                summary = "Could not update move intent during reconciliation."
                results.append(
                    _fail_reconciled_review(
                        db,
                        job,
                        "reconcile_required",
                        summary,
                        action,
                        review_id,
                        retryable=True,
                        now=current,
                        terminal_callback=_review_failed_callback(
                            db, review_id, "reconcile_required", summary, current
                        ),
                    )
                )
                continue
            try:
                safe_move(source, fresh_destination)
            except Exception:
                summary = "Could not complete file move during reconciliation."
                results.append(
                    _fail_reconciled_review(
                        db,
                        job,
                        "move_failed",
                        summary,
                        action,
                        review_id,
                        retryable=True,
                        now=current,
                        terminal_callback=_review_failed_callback(
                            db, review_id, "move_failed", summary, current
                        ),
                    )
                )
                continue
            intent = updated_intent
            destination_name = fresh_destination.name
            destination = fresh_destination
        elif not destination_exists:
            if source_exists:
                try:
                    safe_move(source, destination)
                except Exception:
                    summary = "Could not complete file move during reconciliation."
                    results.append(
                        _fail_reconciled_review(
                            db,
                            job,
                            "move_failed",
                            summary,
                            action,
                            review_id,
                            retryable=True,
                            now=current,
                            terminal_callback=_review_failed_callback(
                                db, review_id, "move_failed", summary, current
                            ),
                        )
                    )
                    continue
            else:
                summary = "File missing during reconciliation."
                results.append(
                    _fail_reconciled_review(
                        db,
                        job,
                        "file_missing",
                        summary,
                        action,
                        review_id,
                        retryable=False,
                        now=current,
                        terminal_callback=_review_failed_callback(
                            db, review_id, "file_missing", summary, current
                        ),
                    )
                )
                continue
        if source.is_file():
            summary = "Quarantined source still exists during reconciliation."
            results.append(
                _fail_reconciled_review(
                    db,
                    job,
                    "reconcile_required",
                    summary,
                    action,
                    review_id,
                    retryable=True,
                    now=current,
                    terminal_callback=_review_failed_callback(
                        db, review_id, "reconcile_required", summary, current
                    ),
                )
            )
            continue
        worker_id = job.get("worker_id") or "worker"
        try:
            _begin_immediate(db)
            current_review = db.conn.execute("SELECT * FROM review_queue WHERE id=?", (review_id,)).fetchone()
            if current_review is None or current_review["status"] != "queued":
                db.conn.rollback()
                summary = "Review state conflict during reconciliation."
                results.append(
                    _fail_reconciled_review(
                        db,
                        job,
                        "review_state_conflict",
                        summary,
                        action,
                        review_id,
                        retryable=False,
                        now=current,
                        terminal_callback=_review_failed_callback(
                            db, review_id, "review_state_conflict", summary, current
                        ),
                    )
                )
                continue
            reconcile_digest = intent.get("digest") or current_review["sha256"]
            if not reconcile_digest:
                reconcile_digest = sha256_file(destination if destination.is_file() else source)
            result = _finalize_move_result(
                db,
                job["id"],
                worker_id,
                dict(current_review),
                action,
                payload.get("metadata"),
                destination_name,
                int(current_review["revision"]),
                current,
                digest=reconcile_digest,
                destination_path=destination,
                from_status=job["status"],
            )
            db.conn.commit()
            results.append({"job_id": job["id"], "status": "succeeded", "result": result})
        except Exception:
            db.conn.rollback()
            summary = "File moved; database finalization requires reconciliation."
            results.append(
                _fail_reconciled_review(
                    db,
                    job,
                    "reconcile_required",
                    summary,
                    action,
                    review_id,
                    retryable=True,
                    now=current,
                    terminal_callback=_review_failed_callback(
                        db, review_id, "reconcile_required", summary, current
                    ),
                )
            )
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
