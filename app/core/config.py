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

    # Health check (keep False on Neon free tier so /health doesn't wake DB)
    health_check_db: bool = False

    # Dispatch worker settings
    dispatch_radius_km: float = 10.0
    dispatch_offer_timeout_seconds: int = 30
    dispatch_worker_concurrency: int = 4
    dispatch_sweep_interval_seconds: float = 1.0
    dispatch_recovery_interval_seconds: float = 0.0

    # AI support settings (optional; falls back to rule-based when unset)
    llm_api_key: str = ""
    llm_base_url: str = "https://api.openai.com/v1"
    llm_model: str = "gpt-4o-mini"
    llm_timeout_seconds: float = 10.0

    # Rate limiting (Redis fixed window)
    rate_limit_enabled: bool = True
    rate_limit_requests_per_minute: int = 10000


@lru_cache
def get_settings() -> Settings:
    return Settings()
