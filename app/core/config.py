from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Environment-based application configuration."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "Tomato Live Dispatch API"
    environment: str = "development"
    log_level: str = "INFO"

    database_url: str = (
        "postgresql+asyncpg://tomato:change-me-local-only@localhost:5432/tomato"
    )
    redis_url: str = "redis://localhost:6379/0"

    jwt_secret_key: str = "replace-with-a-long-random-secret"
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 1440

    enable_eval_endpoints: bool = False
    payment_webhook_secret: str = ""
    payment_webhook_max_age_seconds: int = 300
    rider_offline_after_seconds: int = 60


@lru_cache
def get_settings() -> Settings:
    return Settings()
