"""Application settings loaded from environment variables and ``.env``."""

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class AppSettings(BaseSettings):
    title: str = "Course Service"
    description: str = "API for courses, assignments, submissions, and reviews."
    summary: str = "Course and submission management API"
    version: str = "1.0.0"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_nested_delimiter="__",
        extra="ignore",
    )

    app: AppSettings = Field(default_factory=AppSettings)
    database_url: str = "sqlite+aiosqlite:///./course.db"
    jwt_secret: str = "local-development-secret-change-me"
    jwt_issuer: str = "course-service"
    jwt_audience: str = "course-services"
    checker_base_url: str | None = None
    checker_timeout_seconds: float = Field(default=2.0, gt=0, le=30)
    checker_max_attempts: int = Field(default=3, ge=1, le=8)
    checker_failure_threshold: int = Field(default=3, ge=1, le=20)
    checker_recovery_seconds: float = Field(default=10.0, gt=0, le=300)
    checker_max_concurrency: int = Field(default=8, ge=1, le=100)
    webhook_secret: str = "local-webhook-secret-change-me"
    webhook_clock_skew_seconds: int = Field(default=300, ge=1, le=3600)
    sql_echo: bool = False

    # Lab 7: Redis caching (Cache-Aside), Rate Limiting, and Celery background tasks
    redis_url: str | None = None
    cache_enabled: bool = True
    cache_course_ttl_seconds: int = Field(default=300, ge=1, le=86400)
    cache_students_ttl_seconds: int = Field(default=120, ge=1, le=86400)
    rate_limit_enabled: bool = True
    rate_limit_requests: int = Field(default=60, ge=1, le=10000)
    rate_limit_window_seconds: int = Field(default=60, ge=1, le=3600)
    celery_broker_url: str = "memory://"
    celery_result_backend: str = "cache+memory://"
    celery_task_always_eager: bool = True
    celery_max_retries: int = Field(default=3, ge=0, le=10)
    celery_retry_backoff_seconds: int = Field(default=2, ge=1, le=300)
    celery_task_dedup_ttl_seconds: int = Field(default=3600, ge=10, le=86400)
    idempotency_retention_hours: int = Field(default=24, ge=1, le=720)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return process settings once; tests can clear the cache as needed."""
    return Settings()
