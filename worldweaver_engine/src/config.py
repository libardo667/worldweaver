# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Levi Banks

import os
import secrets
from typing import Optional

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_ENV_FILE = (
    None
    if os.environ.get("PYTEST_CURRENT_TEST")
    or os.environ.get("PYTEST_VERSION")
    or os.environ.get("PYTHON_DOTENV_DISABLED") == "1"
    else ".env"
)


class Settings(BaseSettings):
    """System-wide configuration settings."""

    # LLM Settings
    llm_api_key: Optional[str] = None
    openrouter_api_key: Optional[str] = None
    openai_api_key: Optional[str] = None

    llm_base_url: str = "https://openrouter.ai/api/v1"
    llm_model: str = "google/gemini-3.5-flash"
    embedding_model: str = "openai/text-embedding-3-small"

    llm_temperature: float = 0.7
    llm_max_tokens: int = 2500
    llm_timeout_seconds: int = 30
    llm_retries: int = 2
    llm_frequency_penalty: float = Field(default=0.0, ge=-2.0, le=2.0)
    llm_presence_penalty: float = Field(default=0.0, ge=-2.0, le=2.0)
    llm_city_builder_model: Optional[str] = Field(
        default=None,
        validation_alias="LLM_CITY_BUILDER_MODEL",
    )

    # Cache & Performance
    state_manager_cache_max_size: int = 500
    state_manager_cache_ttl_seconds: int = 3600
    session_consistency_mode: str = Field(
        default="cache",
        validation_alias="WW_SESSION_CONSISTENCY_MODE",
    )

    # World state settings
    enable_world_graph_extraction: bool = True
    enable_world_projection: bool = True
    enable_dev_reset: bool = Field(
        default=False,
        validation_alias="WW_ENABLE_DEV_RESET",
    )

    # Shard / Federation Settings
    city_id: str = Field(default="san_francisco", validation_alias="CITY_ID")
    shard_id: Optional[str] = Field(default=None, validation_alias="SHARD_ID")
    shard_type: str = Field(
        default="city", validation_alias="SHARD_TYPE"
    )  # "city" | "world" | "neighborhood"
    federation_url: Optional[str] = Field(
        default=None, validation_alias="FEDERATION_URL"
    )
    federation_pulse_interval: int = Field(
        default=300, validation_alias="FEDERATION_PULSE_INTERVAL_SECONDS"
    )
    city_db_file: str = Field(default="worldweaver.db", validation_alias="CITY_DB_FILE")
    federation_token: Optional[str] = Field(
        default=None, validation_alias="FEDERATION_TOKEN"
    )
    federation_admission_mode: str = Field(
        default="closed",
        validation_alias="WW_FEDERATION_ADMISSION_MODE",
    )
    node_private_key_path: Optional[str] = Field(
        default=None, validation_alias="WW_NODE_PRIVATE_KEY_PATH"
    )
    public_url: Optional[str] = Field(default=None, validation_alias="WW_PUBLIC_URL")
    client_url: Optional[str] = Field(default=None, validation_alias="WW_CLIENT_URL")
    cors_origins: str = Field(default="*", validation_alias="WW_CORS_ORIGINS")
    trust_cloudflare_proxy: bool = Field(
        default=False, validation_alias="WW_TRUST_CLOUDFLARE_PROXY"
    )
    auth_rate_limit_per_minute: int = Field(
        default=30,
        ge=0,
        validation_alias="WW_AUTH_RATE_LIMIT_PER_MINUTE",
    )
    shard_experience_path: Optional[str] = Field(
        default=None,
        validation_alias="WW_SHARD_EXPERIENCE_PATH",
    )
    model_config = SettingsConfigDict(
        env_file=_ENV_FILE, env_file_encoding="utf-8", extra="ignore"
    )

    def get_effective_api_key(self) -> Optional[str]:
        """Return the most specific API key available."""
        return (
            os.environ.get("OPENROUTER_API_KEY")
            or os.environ.get("LLM_API_KEY")
            or os.environ.get("OPENAI_API_KEY")
            or self.openrouter_api_key
            or self.llm_api_key
            or self.openai_api_key
        )

    def get_cors_origins(self) -> list[str]:
        """Return the steward-configured browser origins without guessing."""
        values = [value.strip() for value in str(self.cors_origins or "").split(",")]
        return [value for value in values if value]

    def is_runtime_ready(self) -> bool:
        """Check if both an API key and a model are configured."""
        return bool(self.get_effective_api_key() and self.llm_model)

    # Auth
    allow_insecure_dev: bool = Field(
        default=False, validation_alias="WW_ALLOW_INSECURE_DEV"
    )
    jwt_secret: str = Field(default="", validation_alias="WW_JWT_SECRET")
    jwt_expire_minutes: int = Field(
        default=60 * 24 * 7, validation_alias="WW_JWT_EXPIRE_MINUTES"
    )
    data_encryption_key: Optional[str] = Field(
        default=None, validation_alias="WW_DATA_ENCRYPTION_KEY"
    )
    resend_api_key: Optional[str] = Field(
        default=None, validation_alias="RESEND_API_KEY"
    )
    resend_from_email: str = Field(
        default="noreply@worldweaver.example.com",
        validation_alias="RESEND_FROM_EMAIL",
    )
    require_email_verification: bool = Field(
        default=False,
        validation_alias="WW_REQUIRE_EMAIL_VERIFICATION",
    )

    @property
    def jwt_configured(self) -> bool:
        return self.jwt_secret.strip() not in {"", "CHANGE_ME_IN_PRODUCTION"}

    @property
    def encryption_configured(self) -> bool:
        key = (self.data_encryption_key or "").strip()
        return key not in {"", "CHANGE_ME_IN_PRODUCTION", self.jwt_secret.strip()}

    @model_validator(mode="after")
    def _local_signing_key(self) -> "Settings":
        if self.allow_insecure_dev and not self.jwt_configured:
            self.jwt_secret = secrets.token_urlsafe(48)
        return self

    def require_runtime_secrets(self) -> None:
        if self.allow_insecure_dev:
            return
        if not self.jwt_configured:
            raise RuntimeError("Set WW_JWT_SECRET to a private signing secret.")
        if not self.encryption_configured:
            raise RuntimeError(
                "Set WW_DATA_ENCRYPTION_KEY independently of WW_JWT_SECRET."
            )


# Global settings instance
settings = Settings()
