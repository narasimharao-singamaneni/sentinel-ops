import os

from dotenv import load_dotenv
from pydantic_settings import BaseSettings, SettingsConfigDict

load_dotenv()


class Settings(BaseSettings):
    DATABASE_URL: str = "postgresql+asyncpg://localhost:5432/person_api"
    MAX_CONCURRENT: int = 10
    SEMAPHORE_TIMEOUT: float = 3.0
    DB_QUERY_TIMEOUT: float = 1.0
    SENTINEL_URL: str | None = None
    # v4 D1 — the shared control-plane secret (same env var name Sentinel
    # reads). Callers present it as `Authorization: Bearer` on the
    # remediation mutator; unconfigured, that route fail-closes with 503
    # (the detail names this env var). The error reporter presents it on
    # analyze posts when configured; the no-op when SENTINEL_URL is unset
    # is unchanged. Read-only surfaces never consult it.
    SENTINEL_CONTROL_TOKEN: str | None = None
    CACHE_TTL: int = 600
    DEFAULT_PAGE_SIZE: int = 20
    MAX_PAGE_SIZE: int = 100

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", case_sensitive=False)


settings = Settings()