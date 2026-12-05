from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://bv:bv@localhost:5432/bv"
    database_url_direct: str = "postgresql+asyncpg://bv:bv@localhost:5432/bv"
    test_database_url: str = "postgresql+asyncpg://bv:bv@localhost:5432/bv_test"
    anthropic_api_key: str = ""
    openai_api_key: str = ""
    resend_api_key: str = ""
    email_from: str = "BizVision AI <ai@notify.bizvision.fi>"
    admin_api_key: str = ""
    # signs the assessment link tokens; at least 32 characters
    assessment_token_secret: str = ""
    # set where the jobs run in their own worker (production); empty: the API runs them
    assessment_worker_url: str = ""
    public_base_url: str = "http://localhost:8000"
    trusted_proxy_count: int = 0
    log_level: str = "INFO"
    enable_docs: bool = False  # serve /docs, /redoc, /openapi.json (local development only)
    eur_per_usd: float = 0.92


@lru_cache
def get_settings() -> Settings:
    return Settings()
