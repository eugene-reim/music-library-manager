import json
import math
import os
import random
import re
import sqlite3
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from uuid import uuid4

from catalog_core import now_iso

ACTIVE_JOB_STATUSES = ("queued", "running", "failed_retryable")
DEFAULT_LEASE_SECONDS = 900
DEFAULT_HEARTBEAT_SECONDS = 10
MAX_RETRY_AFTER_SECONDS = 86400
MAX_SUMMARY_LENGTH = 500
MAX_ERROR_CODE_LENGTH = 100

_FORBIDDEN_DETAIL_KEYS = {
    "payload",
    "payload_json",
    "token",
    "access_token",
    "refresh_token",
    "secret",
    "secrets",
    "password",
    "cookie",
    "cookies",
    "authorization",
    "headers",
    "traceback",
    "exception",
    "error",
    "error_detail",
    "error_details",
    "raw_error",
    "raw_error_message",
}
_ABSOLUTE_PATH_PATTERN = re.compile(r"^(?:/|[A-Za-z]:[\\/]|\\\\)")
_ABSOLUTE_PATH_IN_TEXT = re.compile(
    r"(?:^|(?<=[\s(\[{'\"=,:;]))(?:/[^\s\"',;)\]}]+|[A-Za-z]:[\\/][^\s\"',;)\]}]+)"
)
_BEARER_TOKEN_IN_TEXT = re.compile(r"(?i)\bBearer\s+[^\s,;]+")


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int
    base_delay_seconds: int
    max_delay_seconds: int


DEFAULT_POLICIES = {
    "ingest.process": RetryPolicy(5, 30, 3600),
    "review.apply": RetryPolicy(3, 5, 300),
}


class RetryableJobError(Exception):
    def __init__(self, code, summary, retry_after=None):
        super().__init__(summary)
        self.code = code
        self.summary = summary
        self.retry_after = retry_after


class TerminalJobError(Exception):
    def __init__(self, code, summary):
        super().__init__(summary)
        self.code = code
        self.summary = summary


def _env_int(env, key, default):
    raw = env.get(key)
    if raw is None:
        return default
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def worker_id_from_env() -> str:
    raw = os.environ.get("MUSIC_WORKER_ID")
    value = str(raw).strip() if raw is not None else ""
    return value or "worker-1"


def lease_seconds_from_env() -> int:
    return _env_int(os.environ, "MUSIC_JOB_LEASE_SECONDS", DEFAULT_LEASE_SECONDS)


def heartbeat_seconds_from_env() -> int:
    return _env_int(
        os.environ, "MUSIC_WORKER_HEARTBEAT_SECONDS", DEFAULT_HEARTBEAT_SECONDS
    )


def policy_for(job_type: str, env: Mapping[str, str] | None = None) -> RetryPolicy:
    source = os.environ if env is None else env
    policy = DEFAULT_POLICIES.get(job_type, RetryPolicy(3, 5, 300))
    if job_type == "ingest.process":
        max_attempts = _env_int(source, "MUSIC_INGEST_MAX_ATTEMPTS", policy.max_attempts)
    elif job_type == "review.apply":
        max_attempts = _env_int(source, "MUSIC_REVIEW_MAX_ATTEMPTS", policy.max_attempts)
    else:
        max_attempts = policy.max_attempts
    return RetryPolicy(max_attempts, policy.base_delay_seconds, policy.max_delay_seconds)


def _parse_iso(value):
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment


def _add_seconds(base, seconds):
    moment = _parse_iso(base) + timedelta(seconds=int(seconds))
    return moment.isoformat(timespec="seconds")


def parse_retry_after(value: str | int | None, now: str | None = None) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            return None
        seconds = int(value)
        return min(MAX_RETRY_AFTER_SECONDS, seconds) if seconds > 0 else None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        seconds = int(text)
    except ValueError:
        seconds = None
    if seconds is not None:
        return min(MAX_RETRY_AFTER_SECONDS, seconds) if seconds > 0 else None
    try:
        target = parsedate_to_datetime(text)
    except (IndexError, TypeError, ValueError):
        return None
    if target is None:
        return None
    if target.tzinfo is None:
        target = target.replace(tzinfo=timezone.utc)
    current = _parse_iso(now or now_iso())
    delta = (target - current).total_seconds()
    if delta <= 0:
        return None
    seconds = int(delta)
    if seconds <= 0:
        return None
    return min(MAX_RETRY_AFTER_SECONDS, seconds)


def calculate_retry_delay(
    attempt_count: int,
    policy: RetryPolicy,
    retry_after: int | None = None,
    rng: Callable[[], float] | None = None,
) -> int:
    if retry_after is not None and not isinstance(retry_after, bool):
        try:
            retry_seconds = int(retry_after)
        except (TypeError, ValueError):
            retry_seconds = 0
        if retry_seconds > 0:
            return min(MAX_RETRY_AFTER_SECONDS, retry_seconds)
    attempt = max(1, int(attempt_count or 1))
    exponent = min(attempt - 1, 60)
    base = policy.base_delay_seconds * (2 ** exponent)
    base = max(0, min(policy.max_delay_seconds, base))
    fraction = random.random() if rng is None else rng()
    try:
        fraction = float(fraction)
    except (TypeError, ValueError):
        fraction = 0.0
    if not math.isfinite(fraction):
        fraction = 0.0
    fraction = min(1.0, max(0.0, fraction))
    jitter = base * 0.2 * fraction
    return min(policy.max_delay_seconds, int(base + jitter))


def _logical_inbox_path(value):
    raw = str(value or "").replace("\\", "/").strip()
    if not raw or raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise ValueError("inbox_path must be a relative logical path")
    segments = [part for part in raw.split("/") if part]
    if not segments or any(part in {".", ".."} for part in raw.split("/")):
        raise ValueError("inbox_path must stay inside inbox")
    if segments[0] == "inbox":
        if len(segments) == 1:
            raise ValueError("inbox_path must name a file inside inbox")
        return "/".join(segments)
    if segments[0] in {"library", "quarantine"}:
        raise ValueError("inbox_path must be inside inbox")
    return "inbox/" + "/".join(segments)


def ingest_snapshot_identity(inbox_path: str, size: int, mtime_ns: int) -> str:
    return f"{_logical_inbox_path(inbox_path)}|{int(size)}|{int(mtime_ns)}"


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


def _redact_text(value):
    text = str(value or "")
    text = _BEARER_TOKEN_IN_TEXT.sub("Bearer [redacted]", text)
    return _ABSOLUTE_PATH_IN_TEXT.sub("[redacted]", text)


def _safe_summary(value):
    return _redact_text(value)[:MAX_SUMMARY_LENGTH]


def _safe_error_code(value):
    code = _redact_text(str(value or "job_failed").strip())[:MAX_ERROR_CODE_LENGTH]
    return code or "job_failed"


def _is_unsafe_string(value):
    if _ABSOLUTE_PATH_PATTERN.match(value):
        return True
    lowered = value.casefold()
    return lowered.startswith("bearer ")


def _safe_value(value, depth=0):
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        if _is_unsafe_string(value):
            return _SKIP
        return _redact_text(value)[:MAX_SUMMARY_LENGTH]
    if depth >= 5:
        return _SKIP
    if isinstance(value, dict):
        result = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= 50:
                break
            key_text = str(key)
            if key_text.casefold() in _FORBIDDEN_DETAIL_KEYS:
                continue
            if _is_unsafe_string(key_text):
                continue
            key_text = _redact_text(key_text)[:MAX_SUMMARY_LENGTH]
            safe_item = _safe_value(item, depth + 1)
            if safe_item is not _SKIP:
                result[key_text] = safe_item
        return result
    if isinstance(value, (list, tuple)):
        items = []
        for item in value[:50]:
            safe_item = _safe_value(item, depth + 1)
            if safe_item is not _SKIP:
                items.append(safe_item)
        return items
    return _SKIP


class _Skip:
    pass


_SKIP = _Skip()


def _safe_details(value):
    if not isinstance(value, dict):
        return {}
    cleaned = _safe_value(value)
    return cleaned if isinstance(cleaned, dict) else {}


def _begin_immediate(db):
    if db.conn.in_transaction:
        db.conn.commit()
    db.conn.execute("BEGIN IMMEDIATE")


def _insert_event(db, job_id, event, from_status, to_status, details, now):
    db.conn.execute(
        "INSERT INTO job_events(job_id, event, from_status, to_status, details_json, created_at) "
        "VALUES(?,?,?,?,?,?)",
        (
            job_id,
            event,
            from_status,
            to_status,
            json.dumps(_safe_details(details), ensure_ascii=False),
            now,
        ),
    )


def _insert_audit(
    db,
    *,
    occurred_at,
    worker_id,
    action,
    entity_type,
    entity_id,
    job_id,
    outcome,
    details,
    request_id=None,
):
    db.conn.execute(
        "INSERT INTO audit_events(occurred_at, actor_type, actor_id, action, entity_type, "
        "entity_id, request_id, job_id, outcome, safe_details_json) "
        "VALUES(?, 'worker', ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            occurred_at,
            worker_id,
            action,
            entity_type,
            str(entity_id) if entity_id is not None else None,
            request_id,
            job_id,
            outcome,
            json.dumps(_safe_details(details), ensure_ascii=False),
        ),
    )


def _audit_parts(job, audit, default_suffix):
    info = audit if isinstance(audit, dict) else {}
    action = info.get("action") or f"{job['type']}.{default_suffix}"
    entity_type = info.get("entity_type") or job.get("entity_type") or job["type"]
    entity_id = info.get("entity_id")
    if entity_id is None:
        entity_id = job.get("entity_id")
    request_id = info.get("request_id")
    provided = None
    for key in ("safe_details", "details", "audit_details"):
        if key in info:
            provided = info.get(key)
            break
    return action, entity_type, entity_id, request_id, provided


def _update_heartbeat_success(db, worker_id, job, now):
    db.conn.execute(
        "UPDATE worker_heartbeats SET last_success_job_id=?, last_success_job_type=?, "
        "last_success_at=?, updated_at=? WHERE worker_id=?",
        (job["id"], job["type"], now, now, worker_id),
    )


def _update_heartbeat_error(db, worker_id, error_code, error_summary, now):
    db.conn.execute(
        "UPDATE worker_heartbeats SET last_error_code=?, last_error_summary=?, updated_at=? "
        "WHERE worker_id=?",
        (error_code, error_summary, now, worker_id),
    )


def _lease_seconds(lease_seconds):
    if lease_seconds is not None:
        try:
            value = int(lease_seconds)
        except (TypeError, ValueError):
            value = 0
        if value > 0:
            return value
    return lease_seconds_from_env()


def register_worker(db, worker_id: str, *, now: str | None = None) -> None:
    stamp = now or now_iso()
    try:
        db.conn.execute(
            "INSERT INTO worker_heartbeats(worker_id, started_at, heartbeat_at, status, "
            "current_job_id, current_job_type, last_success_job_id, last_success_job_type, "
            "last_success_at, last_error_code, last_error_summary, updated_at) "
            "VALUES(?, ?, ?, 'idle', NULL, NULL, NULL, NULL, NULL, NULL, NULL, ?) "
            "ON CONFLICT(worker_id) DO UPDATE SET "
            "started_at=excluded.started_at, heartbeat_at=excluded.heartbeat_at, "
            "status='idle', current_job_id=NULL, current_job_type=NULL, "
            "last_error_code=NULL, last_error_summary=NULL, updated_at=excluded.updated_at",
            (worker_id, stamp, stamp, stamp),
        )
        db.conn.commit()
    except Exception:
        db.conn.rollback()
        raise


def refresh_worker(
    db,
    worker_id: str,
    *,
    status: str = "idle",
    current_job_id: str | None = None,
    current_job_type: str | None = None,
    lease_seconds: int | None = None,
    now: str | None = None,
) -> None:
    if status not in ("idle", "running", "stopped"):
        raise ValueError("unsupported worker status")
    stamp = now or now_iso()
    lease = _lease_seconds(lease_seconds)
    try:
        db.conn.execute(
            "INSERT INTO worker_heartbeats(worker_id, started_at, heartbeat_at, status, "
            "current_job_id, current_job_type, updated_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(worker_id) DO UPDATE SET "
            "heartbeat_at=excluded.heartbeat_at, status=excluded.status, "
            "current_job_id=excluded.current_job_id, "
            "current_job_type=excluded.current_job_type, updated_at=excluded.updated_at",
            (worker_id, stamp, stamp, status, current_job_id, current_job_type, stamp),
        )
        if status == "running" and current_job_id:
            lease_until = _add_seconds(stamp, lease)
            cursor = db.conn.execute(
                "UPDATE jobs SET lease_until=?, updated_at=? "
                "WHERE id=? AND worker_id=? AND status='running'",
                (lease_until, stamp, current_job_id, worker_id),
            )
            if cursor.rowcount == 1:
                db.conn.execute(
                    "UPDATE job_attempts SET lease_until=? "
                    "WHERE job_id=? AND worker_id=? AND status='running'",
                    (lease_until, current_job_id, worker_id),
                )
        db.conn.commit()
    except Exception:
        db.conn.rollback()
        raise


def mark_worker_stopped(db, worker_id: str, *, now: str | None = None) -> None:
    stamp = now or now_iso()
    try:
        db.conn.execute(
            "UPDATE worker_heartbeats SET status='stopped', current_job_id=NULL, "
            "current_job_type=NULL, heartbeat_at=?, updated_at=? WHERE worker_id=?",
            (stamp, stamp, worker_id),
        )
        db.conn.commit()
    except Exception:
        db.conn.rollback()
        raise


class _HeartbeatConnection:
    def __init__(self, conn):
        self.conn = conn


class HeartbeatThread(threading.Thread):
    def __init__(
        self,
        db_path: str,
        worker_id: str,
        *,
        interval_seconds: float | None = None,
        lease_seconds: int | None = None,
    ):
        super().__init__(name=f"heartbeat-{worker_id}", daemon=True)
        self.db_path = str(db_path)
        self.worker_id = worker_id
        interval = heartbeat_seconds_from_env() if interval_seconds is None else interval_seconds
        try:
            interval_value = float(interval)
        except (TypeError, ValueError):
            interval_value = 0.0
        if not math.isfinite(interval_value) or interval_value <= 0:
            interval_value = float(heartbeat_seconds_from_env())
        self.interval_seconds = interval_value
        self.lease_seconds = _lease_seconds(lease_seconds)
        self._stop_event = threading.Event()
        self._job_lock = threading.Lock()
        self._current_job_id = None
        self._current_job_type = None

    def set_current_job(
        self, job_id: str | None, job_type: str | None
    ) -> None:
        with self._job_lock:
            self._current_job_id = job_id
            self._current_job_type = job_type if job_id else None

    def stop(self) -> None:
        self._stop_event.set()
        if self.is_alive() and threading.current_thread() is not self:
            self.join()

    def run(self) -> None:
        conn = None
        try:
            conn = sqlite3.connect(self.db_path, timeout=5.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 5000")
            try:
                conn.execute("PRAGMA journal_mode = WAL")
            except sqlite3.OperationalError:
                pass
            db = _HeartbeatConnection(conn)
            while not self._stop_event.is_set():
                with self._job_lock:
                    job_id = self._current_job_id
                    job_type = self._current_job_type
                try:
                    refresh_worker(
                        db,
                        self.worker_id,
                        status="running" if job_id else "idle",
                        current_job_id=job_id,
                        current_job_type=job_type,
                        lease_seconds=self.lease_seconds,
                    )
                except sqlite3.OperationalError:
                    try:
                        conn.rollback()
                    except sqlite3.Error:
                        pass
                if self._stop_event.wait(self.interval_seconds):
                    break
        except sqlite3.OperationalError:
            return
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass


def insert_ingest_job(
    db,
    *,
    inbox_path: str,
    size: int | None,
    mtime_ns: int | None,
    review_id: int | None = None,
    source: str | None = None,
    now: str | None = None,
) -> str:
    stamp = now or now_iso()
    logical = _logical_inbox_path(inbox_path)
    payload = {"inbox_path": logical}
    if size is not None:
        payload["size"] = int(size)
    if mtime_ns is not None:
        payload["mtime_ns"] = int(mtime_ns)
    if review_id is not None:
        payload["review_id"] = review_id
    if source is not None:
        payload["source"] = str(source)
    if size is not None and mtime_ns is not None:
        entity_id = ingest_snapshot_identity(logical, size, mtime_ns)
    else:
        entity_id = logical
    job_id = f"job_{uuid4().hex}"
    max_attempts = policy_for("ingest.process").max_attempts
    db.conn.execute(
        "INSERT INTO jobs(id, type, status, payload_json, review_id, entity_type, entity_id, "
        "attempt_count, max_attempts, created_at, updated_at) "
        "VALUES(?, 'ingest.process', 'queued', ?, ?, 'inbox_file', ?, 0, ?, ?, ?)",
        (
            job_id,
            json.dumps(payload, ensure_ascii=False),
            review_id,
            entity_id,
            max_attempts,
            stamp,
            stamp,
        ),
    )
    _insert_event(
        db,
        job_id,
        "created",
        None,
        "queued",
        {"source": source} if source else {},
        stamp,
    )
    return job_id


def enqueue_ingest_job(
    db,
    *,
    inbox_path: str,
    size: int,
    mtime_ns: int,
    review_id: int | None = None,
    source: str | None = None,
    now: str | None = None,
) -> str | None:
    logical = _logical_inbox_path(inbox_path)
    snapshot = ingest_snapshot_identity(logical, size, mtime_ns)
    _begin_immediate(db)
    try:
        rows = db.conn.execute(
            "SELECT status, entity_id, payload_json FROM jobs "
            "WHERE type='ingest.process' AND (entity_id=? OR status IN (?, ?, ?))",
            (snapshot, *ACTIVE_JOB_STATUSES),
        ).fetchall()
        for row in rows:
            if row["entity_id"] == snapshot:
                db.conn.rollback()
                return None
            payload = _safe_json(row["payload_json"], {})
            try:
                payload_inbox = _logical_inbox_path(payload.get("inbox_path"))
            except ValueError:
                payload_inbox = None
            if payload_inbox == logical:
                db.conn.rollback()
                return None
        job_id = insert_ingest_job(
            db,
            inbox_path=logical,
            size=size,
            mtime_ns=mtime_ns,
            review_id=review_id,
            source=source,
            now=now,
        )
        db.conn.commit()
    except sqlite3.IntegrityError as exc:
        db.conn.rollback()
        if "unique" in str(exc).casefold():
            return None
        raise
    except Exception:
        db.conn.rollback()
        raise
    return job_id


def claim_next_job(
    db,
    worker_id: str,
    *,
    job_types: tuple[str, ...] = ("review.apply", "ingest.process"),
    lease_seconds: int | None = None,
    now: str | None = None,
) -> dict | None:
    job_types = tuple(job_types or ())
    if not job_types:
        return None
    current = now or now_iso()
    lease = _lease_seconds(lease_seconds)
    lease_until = _add_seconds(current, lease)
    placeholders = ",".join("?" for _ in job_types)
    _begin_immediate(db)
    try:
        row = db.conn.execute(
            f"SELECT id FROM jobs WHERE type IN ({placeholders}) AND status='queued' "
            "AND (next_run_at IS NULL OR next_run_at <= ?) "
            "ORDER BY created_at, id LIMIT 1",
            (*job_types, current),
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
        job_row = db.conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        db.conn.execute(
            "INSERT INTO job_attempts(job_id, attempt_number, worker_id, status, started_at, lease_until) "
            "VALUES(?,?,?,'running',?,?)",
            (job_id, job_row["attempt_count"], worker_id, current, lease_until),
        )
        _insert_event(
            db,
            job_id,
            "claimed",
            "queued",
            "running",
            {"worker_id": worker_id},
            current,
        )
        db.conn.commit()
    except Exception:
        db.conn.rollback()
        raise
    return _job_dict(job_row)


def promote_due_jobs(db, *, now: str | None = None) -> list[str]:
    current = now or now_iso()
    _begin_immediate(db)
    promoted = []
    try:
        rows = db.conn.execute(
            "SELECT id, next_run_at FROM jobs WHERE status='failed_retryable' "
            "AND next_run_at IS NOT NULL AND next_run_at <= ? "
            "ORDER BY created_at, id",
            (current,),
        ).fetchall()
        for row in rows:
            cursor = db.conn.execute(
                "UPDATE jobs SET status='queued', next_run_at=NULL, lease_until=NULL, updated_at=? "
                "WHERE id=? AND status='failed_retryable'",
                (current, row["id"]),
            )
            if cursor.rowcount != 1:
                continue
            _insert_event(
                db,
                row["id"],
                "retry_ready",
                "failed_retryable",
                "queued",
                {"scheduled_for": row["next_run_at"]},
                current,
            )
            promoted.append(row["id"])
        db.conn.commit()
    except Exception:
        db.conn.rollback()
        raise
    return promoted


def load_job(db, job_id: str) -> dict | None:
    row = db.conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    return _job_dict(row) if row is not None else None


def finish_job_success(
    db,
    job_id: str,
    worker_id: str,
    result: dict,
    *,
    now: str | None = None,
    audit: dict | None = None,
    update_last_success: bool = True,
) -> dict:
    """Mark a running job owned by worker_id as succeeded.

    Does not begin or commit; the caller owns the transaction. Raises ValueError
    when job_id does not exist. If the job is not running with a matching
    worker_id (terminal, recovered, or claimed by another worker), makes no
    mutation and returns {"job_id", "status": "rejected", "current_status",
    "error_code": "job_not_owned", "result": {}}.
    """
    stamp = now or now_iso()
    row = db.conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if row is None:
        raise ValueError(f"job not found: {job_id}")
    job = dict(row)
    result_payload = _safe_details(result)
    cursor = db.conn.execute(
        "UPDATE jobs SET status='succeeded', result_json=?, finished_at=?, updated_at=?, "
        "lease_until=NULL, next_run_at=NULL, error_code=NULL, error_summary=NULL "
        "WHERE id=? AND status='running' AND worker_id=?",
        (json.dumps(result_payload, ensure_ascii=False), stamp, stamp, job_id, worker_id),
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
        "SELECT id FROM job_attempts WHERE job_id=? AND status='running' ORDER BY id DESC LIMIT 1",
        (job_id,),
    ).fetchone()
    if attempt is None:
        attempt = db.conn.execute(
            "SELECT id FROM job_attempts WHERE job_id=? ORDER BY id DESC LIMIT 1",
            (job_id,),
        ).fetchone()
    if attempt is not None:
        db.conn.execute(
            "UPDATE job_attempts SET status='succeeded', finished_at=?, lease_until=NULL WHERE id=?",
            (stamp, attempt["id"]),
        )
    _insert_event(db, job_id, "completed", "running", "succeeded", result_payload, stamp)
    action, entity_type, entity_id, request_id, provided = _audit_parts(
        job, audit, "succeeded"
    )
    details = _safe_details(provided) if provided is not None else result_payload
    _insert_audit(
        db,
        occurred_at=stamp,
        worker_id=worker_id,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        request_id=request_id,
        job_id=job_id,
        outcome="succeeded",
        details=details,
    )
    if update_last_success:
        _update_heartbeat_success(db, worker_id, job, stamp)
    return {"job_id": job_id, "status": "succeeded", "result": result_payload}


def _job_max_attempts(job, policy):
    value = job.get("max_attempts")
    if value is None:
        return policy.max_attempts
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return policy.max_attempts
    return parsed if parsed > 0 else policy.max_attempts


def fail_job(
    db,
    job_id: str,
    worker_id: str,
    error_code: str,
    error_summary: str,
    *,
    retryable: bool = False,
    retry_after: int | None = None,
    now: str | None = None,
    audit: dict | None = None,
    terminal_callback: Callable | None = None,
    clear_result: bool = False,
) -> dict:
    """Record a retryable or terminal failure for a running job owned by worker_id.

    Owns its BEGIN IMMEDIATE transaction. If the job is missing, not running, or
    owned by another worker, rolls back without mutating anything and returns
    {"job_id", "status": "rejected", "current_status", "error_code",
    "error_summary"}. A terminal_callback is only invoked for an applied
    terminal failure.
    """
    stamp = now or now_iso()
    code = _safe_error_code(error_code)
    summary = _safe_summary(error_summary)
    _begin_immediate(db)
    try:
        row = db.conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None or row["status"] != "running" or row["worker_id"] != worker_id:
            current_status = row["status"] if row is not None else None
            db.conn.rollback()
            return {
                "job_id": job_id,
                "status": "rejected",
                "current_status": current_status,
                "error_code": code,
                "error_summary": summary,
            }
        job = dict(row)
        policy = policy_for(job["type"])
        max_attempts = _job_max_attempts(job, policy)
        attempt_count = int(job["attempt_count"] or 0)
        will_retry = bool(retryable) and attempt_count < max_attempts
        from_status = job["status"]
        result_fragment = ", result_json=NULL" if clear_result else ""
        if will_retry:
            delay = calculate_retry_delay(
                attempt_count, policy, retry_after=retry_after
            )
            next_run_at = _add_seconds(stamp, delay)
            status = "failed_retryable"
            cursor = db.conn.execute(
                "UPDATE jobs SET status=?, error_code=?, error_summary=?, next_run_at=?, "
                "finished_at=NULL, lease_until=NULL, updated_at=? "
                f"{result_fragment} WHERE id=? AND status='running' AND worker_id=?",
                (status, code, summary, next_run_at, stamp, job_id, worker_id),
            )
            attempt_status = "failed_retryable"
            event_name = "retry_scheduled"
            event_details = {
                "error_code": code,
                "error_summary": summary,
                "attempt_count": attempt_count,
                "max_attempts": max_attempts,
                "next_run_at": next_run_at,
                "retryable": True,
            }
        else:
            next_run_at = None
            status = "failed_terminal"
            cursor = db.conn.execute(
                "UPDATE jobs SET status=?, error_code=?, error_summary=?, next_run_at=NULL, "
                "finished_at=?, lease_until=NULL, updated_at=? "
                f"{result_fragment} WHERE id=? AND status='running' AND worker_id=?",
                (status, code, summary, stamp, stamp, job_id, worker_id),
            )
            attempt_status = "failed_terminal"
            event_name = "failed"
            event_details = {
                "error_code": code,
                "error_summary": summary,
                "attempt_count": attempt_count,
                "max_attempts": max_attempts,
            }
        if cursor.rowcount != 1:
            current = db.conn.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
            current_status = current["status"] if current is not None else None
            db.conn.rollback()
            return {
                "job_id": job_id,
                "status": "rejected",
                "current_status": current_status,
                "error_code": code,
                "error_summary": summary,
            }
        attempt = db.conn.execute(
            "SELECT id FROM job_attempts WHERE job_id=? AND status='running' ORDER BY id DESC LIMIT 1",
            (job_id,),
        ).fetchone()
        if attempt is None:
            attempt = db.conn.execute(
                "SELECT id FROM job_attempts WHERE job_id=? ORDER BY id DESC LIMIT 1",
                (job_id,),
            ).fetchone()
        if attempt is not None:
            db.conn.execute(
                "UPDATE job_attempts SET status=?, error_code=?, error_summary=?, "
                "finished_at=?, lease_until=NULL WHERE id=?",
                (attempt_status, code, summary, stamp, attempt["id"]),
            )
        _insert_event(
            db, job_id, event_name, from_status, status, event_details, stamp
        )
        action, entity_type, entity_id, request_id, provided = _audit_parts(
            job, audit, "failed"
        )
        provided_details = _safe_details(provided) if provided is not None else {}
        audit_details = {**provided_details, **event_details}
        _insert_audit(
            db,
            occurred_at=stamp,
            worker_id=worker_id,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            request_id=request_id,
            job_id=job_id,
            outcome="failed",
            details=audit_details,
        )
        _update_heartbeat_error(db, worker_id, code, summary, stamp)
        if status == "failed_terminal" and terminal_callback is not None:
            terminal_callback()
        db.conn.commit()
    except Exception:
        db.conn.rollback()
        raise
    response = {
        "job_id": job_id,
        "status": status,
        "error_code": code,
        "error_summary": summary,
    }
    if next_run_at is not None:
        response["next_run_at"] = next_run_at
    return response


def record_move_intent(
    db,
    job_id: str,
    worker_id: str,
    intent: dict,
    *,
    now: str | None = None,
) -> None:
    """Persist a durable move intent for a running job owned by worker_id."""
    stamp = now or now_iso()
    safe_intent = _safe_details(intent)
    if not safe_intent or not safe_intent.get("step"):
        raise ValueError("move intent must include a step")
    _begin_immediate(db)
    try:
        row = db.conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise ValueError(f"job not found: {job_id}")
        if row["status"] != "running" or row["worker_id"] != worker_id:
            raise RuntimeError("job is not running and owned by this worker")
        cursor = db.conn.execute(
            "UPDATE jobs SET result_json=?, updated_at=? "
            "WHERE id=? AND status='running' AND worker_id=?",
            (
                json.dumps(safe_intent, ensure_ascii=False),
                stamp,
                job_id,
                worker_id,
            ),
        )
        if cursor.rowcount != 1:
            raise RuntimeError("job is not running and owned by this worker")
        _insert_event(
            db, job_id, "move_intent", "running", "running", safe_intent, stamp
        )
        db.conn.commit()
    except Exception:
        db.conn.rollback()
        raise


def requeue_job_immediately(
    db,
    job_id: str,
    worker_id: str,
    error_code: str,
    error_summary: str,
    *,
    now: str | None = None,
) -> dict:
    """Return a job to queued without a retry delay, clearing any move intent."""
    stamp = now or now_iso()
    code = _safe_error_code(error_code)
    summary = _safe_summary(error_summary)
    _begin_immediate(db)
    try:
        row = db.conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            db.conn.rollback()
            return {
                "job_id": job_id,
                "status": "rejected",
                "current_status": None,
                "error_code": code,
                "error_summary": summary,
            }
        job = dict(row)
        if job["status"] not in ("running", "failed_retryable") or job.get(
            "worker_id"
        ) != worker_id:
            db.conn.rollback()
            return {
                "job_id": job_id,
                "status": "rejected",
                "current_status": job["status"],
                "error_code": code,
                "error_summary": summary,
            }
        from_status = job["status"]
        cursor = db.conn.execute(
            "UPDATE jobs SET status='queued', result_json=NULL, next_run_at=NULL, "
            "lease_until=NULL, worker_id=NULL, finished_at=NULL, error_code=?, "
            "error_summary=?, updated_at=? "
            "WHERE id=? AND status=? AND worker_id=?",
            (code, summary, stamp, job_id, from_status, worker_id),
        )
        if cursor.rowcount != 1:
            current = db.conn.execute(
                "SELECT status FROM jobs WHERE id=?", (job_id,)
            ).fetchone()
            db.conn.rollback()
            return {
                "job_id": job_id,
                "status": "rejected",
                "current_status": current["status"] if current is not None else None,
                "error_code": code,
                "error_summary": summary,
            }
        db.conn.execute(
            "UPDATE job_attempts SET status='failed_retryable', error_code=?, "
            "error_summary=?, finished_at=?, lease_until=NULL "
            "WHERE job_id=? AND status='running'",
            (code, summary, stamp, job_id),
        )
        _insert_event(
            db,
            job_id,
            "requeued",
            from_status,
            "queued",
            {"error_code": code, "error_summary": summary},
            stamp,
        )
        _insert_audit(
            db,
            occurred_at=stamp,
            worker_id=worker_id,
            action=f"{job['type']}.requeued",
            entity_type=job.get("entity_type") or job["type"],
            entity_id=job.get("entity_id"),
            job_id=job_id,
            outcome="requeued",
            details={"error_code": code, "error_summary": summary},
        )
        db.conn.commit()
    except Exception:
        db.conn.rollback()
        raise
    return {
        "job_id": job_id,
        "status": "queued",
        "error_code": code,
        "error_summary": summary,
    }


def recover_expired_jobs(
    db, *, now: str | None = None, startup: bool = False
) -> list[dict]:
    current = now or now_iso()
    _begin_immediate(db)
    recovered = []
    try:
        if startup:
            rows = db.conn.execute(
                "SELECT * FROM jobs WHERE status='running' ORDER BY created_at, id"
            ).fetchall()
        else:
            rows = db.conn.execute(
                "SELECT * FROM jobs WHERE status='running' AND lease_until IS NOT NULL "
                "AND lease_until <= ? ORDER BY created_at, id",
                (current,),
            ).fetchall()
        for row in rows:
            job = dict(row)
            intent = _safe_json(job.get("result_json"), {})
            if intent.get("step") == "moving":
                continue
            policy = policy_for(job["type"])
            max_attempts = _job_max_attempts(job, policy)
            attempt_count = int(job["attempt_count"] or 0)
            will_retry = attempt_count < max_attempts
            code = "lease_expired"
            summary = "Worker lease expired before the job completed."
            db.conn.execute(
                "UPDATE job_attempts SET status='interrupted', error_code=?, error_summary=?, "
                "finished_at=?, lease_until=NULL WHERE job_id=? AND status='running'",
                (code, summary, current, job["id"]),
            )
            if will_retry:
                if startup:
                    next_run_at = current
                else:
                    delay = calculate_retry_delay(attempt_count, policy)
                    next_run_at = _add_seconds(current, delay)
                db.conn.execute(
                    "UPDATE jobs SET status='failed_retryable', error_code=?, error_summary=?, "
                    "next_run_at=?, finished_at=NULL, lease_until=NULL, updated_at=? "
                    "WHERE id=? AND status='running'",
                    (code, summary, next_run_at, current, job["id"]),
                )
                status = "failed_retryable"
                details = {
                    "error_code": code,
                    "error_summary": summary,
                    "attempt_count": attempt_count,
                    "max_attempts": max_attempts,
                    "next_run_at": next_run_at,
                    "retryable": True,
                }
                _insert_event(
                    db,
                    job["id"],
                    "retry_scheduled",
                    "running",
                    status,
                    details,
                    current,
                )
            else:
                next_run_at = None
                db.conn.execute(
                    "UPDATE jobs SET status='failed_terminal', error_code=?, error_summary=?, "
                    "next_run_at=NULL, finished_at=?, lease_until=NULL, updated_at=? "
                    "WHERE id=? AND status='running'",
                    (code, summary, current, current, job["id"]),
                )
                status = "failed_terminal"
                details = {
                    "error_code": code,
                    "error_summary": summary,
                    "attempt_count": attempt_count,
                    "max_attempts": max_attempts,
                }
                _insert_event(
                    db,
                    job["id"],
                    "failed",
                    "running",
                    status,
                    details,
                    current,
                )
            _insert_audit(
                db,
                occurred_at=current,
                worker_id=job.get("worker_id") or "worker",
                action=f"{job['type']}.failed",
                entity_type=job.get("entity_type") or job["type"],
                entity_id=job.get("entity_id"),
                job_id=job["id"],
                outcome="failed",
                details=details,
            )
            entry = {
                "job_id": job["id"],
                "status": status,
                "error_code": code,
                "error_summary": summary,
            }
            if next_run_at is not None:
                entry["next_run_at"] = next_run_at
            recovered.append(entry)
        db.conn.commit()
    except Exception:
        db.conn.rollback()
        raise
    return recovered
