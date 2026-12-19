from typing import Literal

from pydantic import BaseModel, ConfigDict


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"
    database: Literal["ok"] = "ok"
    app_name: str
    environment: str


class HealthErrorResponse(BaseModel):
    status: Literal["error"] = "error"
    database: Literal["error"] = "error"
    app_name: str
    environment: str


class MetaResponse(BaseModel):
    api_version: str
    api_prefix: str
    app_name: str
    environment: str


class ArtistResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    name_key: str
    musicbrainz_id: str | None = None
    created_at: str


class ArtistListResponse(BaseModel):
    items: list[ArtistResponse]
    total: int
    limit: int
    offset: int
