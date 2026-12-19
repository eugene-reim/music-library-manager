from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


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
    sqlite_wal: bool = True
    sqlite_busy_timeout_ms: int = Field(default=5000, ge=0)
    debug: bool = False

    @property
    def database_url(self) -> str:
        path = self.database_path.expanduser().resolve()
        return f"sqlite:///{path.as_posix()}"
