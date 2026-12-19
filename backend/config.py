from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="MLM_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "Music Library Manager"
    environment: str = "development"
    api_prefix: str = "/api/v1"
    database_path: Path = Path("/music/database/catalog.sqlite3")
    frontend_dist_path: Path = Path("frontend/build")
    sqlite_wal: bool = True
    sqlite_busy_timeout_ms: int = Field(default=5000, ge=0)
    worker_stale_seconds: int = Field(default=300, ge=1)
    debug: bool = False

    @field_validator("database_path", "frontend_dist_path", mode="before")
    @classmethod
    def validate_paths_not_empty(cls, value):
        if value is None or str(value).strip() == "":
            raise ValueError("path setting must not be empty")
        return value

    @field_validator("api_prefix")
    @classmethod
    def validate_api_prefix(cls, value: str) -> str:
        if (
            not isinstance(value, str)
            or not value.startswith("/")
            or value.endswith("/")
            or "//" in value
        ):
            raise ValueError("api_prefix must start with '/' and must not end with '/' or contain '//'")
        return value

    @property
    def database_url(self) -> str:
        path = self.database_path.expanduser().resolve()
        return URL.create("sqlite", database=str(path)).render_as_string(hide_password=False)
