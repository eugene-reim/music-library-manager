from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class WorkerHealthResponse(BaseModel):
    status: Literal["ready", "busy", "stale", "offline"]
    worker_id: str | None = None
    heartbeat_at: str | None = None
    current_job_id: str | None = None
    current_job_type: str | None = None
    last_success_job_id: str | None = None
    last_success_job_type: str | None = None
    last_success_at: str | None = None


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"
    database: Literal["ok"] = "ok"
    app_name: str
    environment: str
    worker: WorkerHealthResponse


class HealthErrorResponse(BaseModel):
    status: Literal["error"] = "error"
    database: Literal["error"] = "error"
    app_name: str
    environment: str
    worker: WorkerHealthResponse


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


VERSION_TYPES = (
    "original",
    "slowed",
    "sped_up",
    "remix",
    "acoustic",
    "instrumental",
    "live",
    "radio_edit",
    "extended",
    "remaster",
    "cover",
    "bass_boosted",
    "8d",
    "other",
)


class ReviewResponse(BaseModel):
    id: int
    inbox_path: str | None = None
    quarantined_path: str | None = None
    sha256: str | None = None
    title: str | None = None
    artist: str | None = None
    album: str | None = None
    reason: str
    details: dict = Field(default_factory=dict)
    status: str
    revision: int
    created_at: str
    resolved_at: str | None = None
    resolution_note: str | None = None


class ReviewListResponse(BaseModel):
    items: list[ReviewResponse]
    total: int
    limit: int
    offset: int


class ReviewApproveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    artist: str
    title: str
    album: str | None = None
    albumartist: str | None = None
    track: int | None = Field(default=None, ge=1)
    disc: int | None = Field(default=None, ge=1)
    date: str | None = None
    version_type: Literal[
        "original",
        "slowed",
        "sped_up",
        "remix",
        "acoustic",
        "instrumental",
        "live",
        "radio_edit",
        "extended",
        "remaster",
        "cover",
        "bass_boosted",
        "8d",
        "other",
    ] | None = None
    base_title: str | None = None
    version_flags: list[str] | None = None

    @field_validator("artist", "title")
    @classmethod
    def strip_required_text(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("must not be empty")
        return cleaned

    @field_validator("version_flags")
    @classmethod
    def normalize_flags(cls, value: list[str] | None):
        if value is None:
            return None
        return sorted({str(item).strip() for item in value if str(item).strip()})


class ReviewRejectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: str

    @field_validator("note")
    @classmethod
    def strip_note(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("must not be empty")
        return cleaned


class ReviewRequeueRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class JobAcceptedResponse(BaseModel):
    job_id: str
    status: Literal["queued"] = "queued"
