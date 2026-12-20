import hashlib
import json
from datetime import datetime, timezone
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.db import get_db
from backend.errors import problem_response, request_id_for
from backend.schemas import (
    JobAcceptedResponse,
    ReviewApproveRequest,
    ReviewListResponse,
    ReviewRejectRequest,
    ReviewRequeueRequest,
    ReviewResponse,
)

router = APIRouter(tags=["reviews"])
ACTOR_ID = "local_operator"


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _logical_path(value, volume):
    if not value:
        return value
    raw = str(value).replace("\\", "/")
    if raw.startswith(("inbox/", "library/", "quarantine/")):
        return raw
    parts = [part for part in raw.split("/") if part]
    for index, part in enumerate(parts):
        if part in {"inbox", "library", "quarantine"}:
            return "/".join(parts[index:])
    name = parts[-1] if parts else raw
    return f"{volume}/{name}"


def _review_dict(row):
    item = dict(row)
    raw_details = item.pop("details_json", "{}")
    try:
        item["details"] = json.loads(raw_details or "{}")
    except (TypeError, ValueError):
        item["details"] = {}
    item["revision"] = int(item.get("revision") or 1)
    item["inbox_path"] = _logical_path(item.get("inbox_path"), "inbox")
    item["quarantined_path"] = _logical_path(item.get("quarantined_path"), "quarantine")
    return item


def _parse_if_match(value):
    if value is None or not str(value).strip():
        return None
    text_value = str(value).strip()
    if text_value.startswith("W/"):
        return None
    text_value = text_value.strip('"')
    try:
        revision = int(text_value)
    except ValueError:
        return None
    return revision if revision > 0 else None


def _canonical_body(payload):
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _body_hash(payload):
    return hashlib.sha256(_canonical_body(payload).encode("utf-8")).hexdigest()


def _idempotency_lookup(db, key, method, path):
    return db.execute(
        text(
            "SELECT * FROM idempotency_keys WHERE key=:key AND method=:method "
            "AND path=:path AND actor_id=:actor"
        ),
        {"key": key, "method": method, "path": path, "actor": ACTOR_ID},
    ).mappings().first()


def _replay_idempotent(row, body_hash, request, status_code):
    if row["body_hash"] != body_hash:
        return problem_response(
            status=409,
            code="idempotency_conflict",
            title="Idempotency key conflict",
            detail="This Idempotency-Key was already used with a different request body. "
            "Use the original body or a new Idempotency-Key.",
            instance=request.url.path,
            request_id=request_id_for(request),
        )
    return JSONResponse(status_code=int(row["response_status"] or status_code), content=json.loads(row["response_json"]))


def _insert_audit(db, *, action, entity_id, request_id, job_id, outcome="accepted", details=None, occurred_at=None):
    db.execute(
        text(
            "INSERT INTO audit_events(occurred_at, actor_type, actor_id, action, entity_type, "
            "entity_id, request_id, job_id, outcome, safe_details_json) VALUES("
            ":occurred_at, 'api', :actor_id, :action, 'review', :entity_id, :request_id, "
            ":job_id, :outcome, :details)"
        ),
        {
            "occurred_at": occurred_at or _now(),
            "actor_id": ACTOR_ID,
            "action": action,
            "entity_id": str(entity_id),
            "request_id": request_id,
            "job_id": job_id,
            "outcome": outcome,
            "details": json.dumps(details or {}, ensure_ascii=False),
        },
    )


@router.get("/reviews", response_model=ReviewListResponse)
def list_reviews(
    status: str | None = Query(default=None),
    reason: str | None = Query(default=None),
    artist: str | None = Query(default=None),
    date: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    clauses = []
    params = {}
    if status:
        clauses.append("status = :status")
        params["status"] = status
    if reason:
        clauses.append("reason = :reason")
        params["reason"] = reason
    if artist:
        clauses.append("artist LIKE :artist")
        params["artist"] = f"%{artist}%"
    if date:
        clauses.append("substr(created_at, 1, 10) = :date")
        params["date"] = date
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    total = db.execute(text(f"SELECT COUNT(*) FROM review_queue{where}"), params).scalar_one()
    params["limit"] = limit
    params["offset"] = offset
    rows = db.execute(
        text(f"SELECT * FROM review_queue{where} ORDER BY created_at DESC, id DESC LIMIT :limit OFFSET :offset"),
        params,
    ).mappings().all()
    return {
        "items": [_review_dict(row) for row in rows],
        "total": int(total),
        "limit": limit,
        "offset": offset,
    }


@router.get("/reviews/{review_id}", response_model=ReviewResponse)
def get_review(review_id: int, request: Request, response: Response, db: Session = Depends(get_db)):
    review = db.execute(
        text("SELECT * FROM review_queue WHERE id=:id"),
        {"id": review_id},
    ).mappings().first()
    if review is None:
        return problem_response(
            status=404,
            code="review_not_found",
            title="Review not found",
            detail=f"Review {review_id} does not exist. Check the review list for valid identifiers.",
            instance=request.url.path,
            request_id=request_id_for(request),
        )
    item = _review_dict(review)
    response.headers["ETag"] = f'"{item["revision"]}"'
    return item


def _command(request, db, review_id, action, payload, body_dict, idempotency_key, if_match):
    request_id = request_id_for(request)
    if idempotency_key is None or not str(idempotency_key).strip():
        return problem_response(
            status=400,
            code="missing_idempotency_key",
            title="Missing Idempotency-Key",
            detail="Provide a unique Idempotency-Key header for every mutating request.",
            instance=request.url.path,
            request_id=request_id,
        )
    idempotency_key = str(idempotency_key).strip()
    expected_revision = _parse_if_match(if_match)
    if if_match is None or not str(if_match).strip():
        return problem_response(
            status=428,
            code="if_match_required",
            title="If-Match required",
            detail="Provide the current review revision in the If-Match header, for example If-Match: \"1\".",
            instance=request.url.path,
            request_id=request_id,
        )
    if expected_revision is None:
        return problem_response(
            status=400,
            code="invalid_if_match",
            title="Invalid If-Match",
            detail="If-Match must contain a positive integer revision such as \"1\".",
            instance=request.url.path,
            request_id=request_id,
        )
    body_hash = _body_hash(body_dict)
    existing_idempotency = _idempotency_lookup(db, idempotency_key, "POST", request.url.path)
    if existing_idempotency is not None:
        return _replay_idempotent(existing_idempotency, body_hash, request, 202)

    review = db.execute(
        text("SELECT * FROM review_queue WHERE id=:id"),
        {"id": review_id},
    ).mappings().first()
    if review is None:
        return problem_response(
            status=404,
            code="review_not_found",
            title="Review not found",
            detail=f"Review {review_id} does not exist. Check the review list for valid identifiers.",
            instance=request.url.path,
            request_id=request_id,
        )
    if review.get("review_kind", "file") != "file":
        return problem_response(
            status=409,
            code="review_kind_not_supported",
            title="Review action not supported",
            detail="Only file reviews can be acted on through this endpoint.",
            instance=request.url.path,
            request_id=request_id,
        )
    if int(review["revision"]) != expected_revision:
        return problem_response(
            status=412,
            code="stale_revision",
            title="Review revision is stale",
            detail=(
                f"Review revision is {review['revision']} but If-Match provided {expected_revision}. "
                "Reload the review and retry with the current ETag."
            ),
            instance=request.url.path,
            request_id=request_id,
        )
    active_job = db.execute(
        text(
            "SELECT id FROM jobs WHERE type='review.apply' AND review_id=:id "
            "AND status IN ('queued', 'running', 'failed_retryable') "
            "ORDER BY created_at DESC, id DESC LIMIT 1"
        ),
        {"id": review_id},
    ).mappings().first()
    if active_job is not None:
        return problem_response(
            status=409,
            code="review_job_active",
            title="Review decision already queued",
            detail=(
                f"Job {active_job['id']} is already queued, running or waiting for retry "
                "for this review. Wait for it to finish before sending another decision."
            ),
            instance=request.url.path,
            request_id=request_id,
        )
    allowed_statuses = {"pending", "failed"}
    if review["status"] not in allowed_statuses:
        return problem_response(
            status=409,
            code="review_state_conflict",
            title="Review state conflict",
            detail=(
                f"Review status is '{review['status']}', but action '{action}' requires one of: "
                f"{', '.join(sorted(allowed_statuses))}. Reload the review and correct the action."
            ),
            instance=request.url.path,
            request_id=request_id,
        )

    now = _now()
    job_id = f"job_{uuid4().hex}"
    payload_data = {
        "review_id": review_id,
        "action": action,
        "expected_revision": int(review["revision"]),
        "sha256": review["sha256"],
    }
    changed_fields = []
    if action == "approve":
        metadata = {key: value for key, value in payload.model_dump().items() if value is not None}
        payload_data["metadata"] = metadata
        changed_fields = sorted(metadata)
    elif action == "reject":
        payload_data["note"] = payload.note
        changed_fields = ["note"]
    response_data = {"job_id": job_id, "status": "queued"}
    try:
        db.execute(
            text(
                "INSERT INTO jobs(id, type, status, payload_json, review_id, entity_type, "
                "entity_id, revision, idempotency_key, created_at, updated_at) VALUES("
                ":id, 'review.apply', 'queued', :payload, :review_id, 'review', :entity_id, "
                ":revision, :idempotency_key, :created_at, :updated_at)"
            ),
            {
                "id": job_id,
                "payload": json.dumps(payload_data, ensure_ascii=False),
                "review_id": review_id,
                "entity_id": str(review_id),
                "revision": int(review["revision"]),
                "idempotency_key": idempotency_key,
                "created_at": now,
                "updated_at": now,
            },
        )
        db.execute(
            text(
                "INSERT INTO job_events(job_id, event, from_status, to_status, details_json, created_at) "
                "VALUES(:job_id, 'created', NULL, 'queued', :details, :created_at)"
            ),
            {
                "job_id": job_id,
                "details": json.dumps({"action": action}, ensure_ascii=False),
                "created_at": now,
            },
        )
        db.execute(
            text(
                "INSERT INTO idempotency_keys(key, method, path, actor_id, body_hash, "
                "response_status, response_json, job_id, created_at) VALUES("
                ":key, 'POST', :path, :actor_id, :body_hash, 202, :response_json, :job_id, :created_at)"
            ),
            {
                "key": idempotency_key,
                "path": request.url.path,
                "actor_id": ACTOR_ID,
                "body_hash": body_hash,
                "response_json": json.dumps(response_data, separators=(",", ":")),
                "job_id": job_id,
                "created_at": now,
            },
        )
        _insert_audit(
            db,
            action=f"review.{action}",
            entity_id=review_id,
            request_id=request_id,
            job_id=job_id,
            details={
                "action": action,
                "review_id": review_id,
                "revision": int(review["revision"]),
                "changed_fields": changed_fields,
            },
            occurred_at=now,
        )
        db.commit()
    except IntegrityError:
        db.rollback()
        existing_idempotency = _idempotency_lookup(db, idempotency_key, "POST", request.url.path)
        if existing_idempotency is not None:
            return _replay_idempotent(existing_idempotency, body_hash, request, 202)
        active_job = db.execute(
            text(
                "SELECT id FROM jobs WHERE type='review.apply' AND review_id=:id "
                "AND status IN ('queued', 'running', 'failed_retryable') "
                "ORDER BY created_at DESC, id DESC LIMIT 1"
            ),
            {"id": review_id},
        ).mappings().first()
        if active_job is not None:
            return problem_response(
                status=409,
                code="review_job_active",
                title="Review decision already queued",
                detail=(
                    f"Job {active_job['id']} is already queued, running or waiting for retry "
                    "for this review. Wait for it to finish before sending another decision."
                ),
                instance=request.url.path,
                request_id=request_id,
            )
        return problem_response(
            status=500,
            code="internal_error",
            title="Internal server error",
            detail="The command could not be stored. Retry with a new Idempotency-Key after checking the service.",
            instance=request.url.path,
            request_id=request_id,
        )
    return JSONResponse(status_code=202, content=response_data)


@router.post("/reviews/{review_id}/approve", response_model=JobAcceptedResponse, status_code=202)
def approve_review(
    review_id: int,
    request: Request,
    payload: ReviewApproveRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    if_match: str | None = Header(default=None, alias="If-Match"),
    db: Session = Depends(get_db),
):
    return _command(
        request,
        db,
        review_id,
        "approve",
        payload,
        payload.model_dump(mode="json"),
        idempotency_key,
        if_match,
    )


@router.post("/reviews/{review_id}/reject", response_model=JobAcceptedResponse, status_code=202)
def reject_review(
    review_id: int,
    request: Request,
    payload: ReviewRejectRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    if_match: str | None = Header(default=None, alias="If-Match"),
    db: Session = Depends(get_db),
):
    return _command(
        request,
        db,
        review_id,
        "reject",
        payload,
        payload.model_dump(mode="json"),
        idempotency_key,
        if_match,
    )


@router.post("/reviews/{review_id}/requeue", response_model=JobAcceptedResponse, status_code=202)
def requeue_review(
    review_id: int,
    request: Request,
    payload: ReviewRequeueRequest | None = None,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    if_match: str | None = Header(default=None, alias="If-Match"),
    db: Session = Depends(get_db),
):
    body = payload.model_dump(mode="json") if payload is not None else {}
    return _command(
        request,
        db,
        review_id,
        "requeue",
        payload or ReviewRequeueRequest(),
        body,
        idempotency_key,
        if_match,
    )
