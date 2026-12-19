import re
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from backend.db import get_db
from backend.models import Artist
from backend.review_api import router as review_router
from backend.schemas import (
    ArtistListResponse,
    ArtistResponse,
    HealthErrorResponse,
    HealthResponse,
    MetaResponse,
    WorkerHealthResponse,
)

router = APIRouter()
router.include_router(review_router)

_ABSOLUTE_PATH_IN_TEXT = re.compile(
    r"(?:^|(?<=[\s(\[{'\"=,:;]))(?:/[^\s\"',;)\]}]+|[A-Za-z]:[\\/][^\s\"',;)\]}]+)"
)
_BEARER_TOKEN_IN_TEXT = re.compile(r"(?i)\bBearer\s+[^\s,;]+")
WORKER_HEARTBEAT_QUERY = (
    "SELECT * FROM worker_heartbeats "
    "ORDER BY heartbeat_at DESC, updated_at DESC, worker_id LIMIT 1"
)


def _safe_worker_text(value):
    if value is None:
        return None
    text_value = str(value)
    if not text_value:
        return None
    if _ABSOLUTE_PATH_IN_TEXT.search(text_value) or _BEARER_TOKEN_IN_TEXT.search(text_value):
        return None
    return text_value


def _parse_utc_timestamp(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        moment = datetime.fromisoformat(value.strip())
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _worker_health(db: Session, stale_seconds: int) -> WorkerHealthResponse:
    try:
        row = db.execute(text(WORKER_HEARTBEAT_QUERY)).mappings().first()
    except SQLAlchemyError:
        try:
            db.rollback()
        except SQLAlchemyError:
            pass
        return WorkerHealthResponse(status="offline")
    if row is None:
        return WorkerHealthResponse(status="offline")
    raw_status = row.get("status")
    raw_job_id = row.get("current_job_id")
    worker_fields = {
        "worker_id": _safe_worker_text(row.get("worker_id")),
        "heartbeat_at": _safe_worker_text(row.get("heartbeat_at")),
        "current_job_id": _safe_worker_text(raw_job_id),
        "current_job_type": _safe_worker_text(row.get("current_job_type")),
        "last_success_job_id": _safe_worker_text(row.get("last_success_job_id")),
        "last_success_job_type": _safe_worker_text(row.get("last_success_job_type")),
        "last_success_at": _safe_worker_text(row.get("last_success_at")),
    }
    if raw_status == "stopped":
        return WorkerHealthResponse(status="offline", **worker_fields)
    heartbeat = _parse_utc_timestamp(row.get("heartbeat_at"))
    if heartbeat is None:
        return WorkerHealthResponse(status="offline", **worker_fields)
    age_seconds = (datetime.now(timezone.utc) - heartbeat).total_seconds()
    if age_seconds > stale_seconds:
        status = "stale"
    elif raw_job_id:
        status = "busy"
    else:
        status = "ready"
    return WorkerHealthResponse(status=status, **worker_fields)


@router.get(
    "/health",
    response_model=HealthResponse,
    responses={503: {"model": HealthErrorResponse}},
    tags=["service"],
)
def health(request: Request, db: Session = Depends(get_db)):
    settings = request.app.state.settings
    try:
        db.execute(text("SELECT 1"))
    except SQLAlchemyError:
        try:
            db.rollback()
        except SQLAlchemyError:
            pass
        payload = HealthErrorResponse(
            app_name=settings.app_name,
            environment=settings.environment,
            worker=WorkerHealthResponse(status="offline"),
        )
        return JSONResponse(status_code=503, content=payload.model_dump())
    return HealthResponse(
        app_name=settings.app_name,
        environment=settings.environment,
        worker=_worker_health(db, settings.worker_stale_seconds),
    )


@router.get("/meta", response_model=MetaResponse, tags=["service"])
def meta(request: Request):
    settings = request.app.state.settings
    api_version = settings.api_prefix.rstrip("/").rsplit("/", 1)[-1] or "v1"
    return MetaResponse(
        api_version=api_version,
        api_prefix=settings.api_prefix,
        app_name=settings.app_name,
        environment=settings.environment,
    )


@router.get("/artists", response_model=ArtistListResponse, tags=["catalog"])
def list_artists(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    total = db.scalar(select(func.count()).select_from(Artist)) or 0
    rows = db.scalars(
        select(Artist)
        .order_by(Artist.name_key, Artist.id)
        .limit(limit)
        .offset(offset)
    ).all()
    return ArtistListResponse(
        items=[ArtistResponse.model_validate(row) for row in rows],
        total=int(total),
        limit=limit,
        offset=offset,
    )
