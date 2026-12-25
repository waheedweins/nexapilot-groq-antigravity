"""Typed application settings for NexaPilot AI (Groq + GitHub Actions CI)."""

from functools import lru_cache
from typing import Any
from urllib.parse import urlparse

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "NexaPilot AI"
    environment: str = "development"
    api_key: str = "change-me-dev-key"
    log_level: str = "INFO"
    cors_origins: str | list[str] = ["http://localhost:3000"]

    database_url: str = "postgresql+asyncpg://nexapilot:nexapilot@db:5432/nexapilot"

    # --- Groq LLM Settings ---
    llm_provider: str = "groq"
    groq_api_key: str = ""
    groq_main_model: str = "openai/gpt-oss-120b"
    groq_fast_model: str = "openai/gpt-oss-20b"

    # --- Search & Enrichment APIs ---
    tavily_api_key: str = ""
    apollo_api_key: str = ""

    # --- Webhooks & Integration ---
    n8n_webhook_url: str = ""
    n8n_webhook_secret: str = "change-me-webhook-secret"
    webhook_max_skew_seconds: int = 300
    slack_webhook_url: str = ""

    # --- Outreach Providers (Gmail / SendGrid / WhatsApp Business Cloud API) ---
    gmail_access_token: str = ""
    gmail_sender_email: str = ""
    gmail_default_recipient: str = ""
    sendgrid_api_key: str = ""
    sendgrid_from_email: str = ""
    whatsapp_access_token: str = ""
    whatsapp_phone_number_id: str = ""
    whatsapp_default_recipient: str = ""
    whatsapp_template_name: str = ""
    whatsapp_template_lang: str = "en_US"

    # --- Cache & Guardrails ---
    cache_ttl_seconds: int = 86400
    guardrail_fail_closed: bool = False

    # --- Auth0 OIDC Settings ---
    auth0_domain: str = ""
    auth0_audience: str = ""

    # --- LangSmith Telemetry Settings ---
    langsmith_tracing: bool = True
    langsmith_endpoint: str = "https://api.smith.langchain.com"
    langsmith_api_key: str = ""
    langsmith_project: str = "nexapilot-ai"

    # --- Redis & Qdrant Vector Store ---
    redis_url: str = "redis://localhost:6379"
    qdrant_url: str = "http://qdrant:6333"
    qdrant_collection_name: str = "nexapilot_knowledge"
    qdrant_api_key: str | None = None

    @property
    def is_production(self) -> bool:
        return self.environment.lower() == "production"

    @property
    def is_test(self) -> bool:
        return self.environment.lower() in ("test", "ci")

    @is_test.setter
    def is_test(self, value: bool) -> None:
        if value:
            self.environment = "test"
        elif self.is_test:
            self.environment = "development"

    @model_validator(mode="before")
    @classmethod
    def parse_cors_origins(cls, values: dict[str, Any]) -> dict[str, Any]:
        cors = values.get("cors_origins")
        if isinstance(cors, str):
            values["cors_origins"] = [origin.strip() for origin in cors.split(",")]
        return values

    @model_validator(mode="after")
    def validate_production_settings(self) -> "Settings":
        """Fails fast on dangerous default values in production, ignoring test/CI runs."""
        if self.is_production and not self.is_test:
            if self.api_key == "change-me-dev-key":
                raise ValueError(
                    "API_KEY must be changed from default value in production!"
                )
            if self.n8n_webhook_secret == "change-me-webhook-secret":
                raise ValueError(
                    "N8N_WEBHOOK_SECRET must be changed from default value in production!"
                )
            db_host = urlparse(self.database_url).hostname
            if db_host == "db":
                raise ValueError(
                    "DATABASE_URL cannot point to local docker host ('db') in production!"
                )
            if self.llm_provider.lower() == "groq" and not self.groq_api_key:
                raise ValueError(
                    "GROQ_API_KEY must be set in production when LLM_PROVIDER=groq!"
                )
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
