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
)

router = APIRouter()
router.include_router(review_router)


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
        )
        return JSONResponse(status_code=503, content=payload.model_dump())
    return HealthResponse(
        app_name=settings.app_name,
        environment=settings.environment,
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
