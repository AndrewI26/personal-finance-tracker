"""Typed application configuration backed by environment variables and .env."""

from __future__ import annotations

import logging
from datetime import date
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cryptography.fernet import Fernet
from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)


class Settings(BaseSettings):
    """Application settings loaded from environment variables or a local .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Database & Security
    database_url: str = "sqlite:///./data/finance.db"
    encryption_key: str = Field(default="", repr=False)

    # App & Scheduling
    app_base_url: str = "http://localhost:8000"
    timezone: str = "America/Toronto"
    scheduler_enabled: bool = True
    sync_cron_hour: int = Field(default=6, ge=0, le=23)
    digest_anchor_date: date = date(2026, 12, 27)
    digest_hour: int = Field(default=9, ge=0, le=23)

    # Plaid
    plaid_client_id: str = ""
    plaid_secret: str = Field(default="", repr=False)
    plaid_env: Literal["sandbox", "production"] = "sandbox"
    plaid_country_codes: list[str] = Field(default_factory=lambda: ["CA"])
    enable_investments: bool = False

    # Email
    email_provider: Literal["smtp", "resend", "console"] = "console"
    email_to: str = ""
    email_from: str = ""
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_username: str = ""
    smtp_password: str = Field(default="", repr=False)
    resend_api_key: str = Field(default="", repr=False)

    @field_validator(
        "encryption_key",
        "plaid_client_id",
        "plaid_secret",
        "smtp_password",
        "resend_api_key",
        mode="before",
    )
    @classmethod
    def _strip_whitespace(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("app_base_url")
    @classmethod
    def _validate_base_url(cls, value: str) -> str:
        cleaned = value.strip()
        if not (cleaned.startswith("http://") or cleaned.startswith("https://")):
            raise ValueError("APP_BASE_URL must start with http:// or https://")
        return cleaned

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Unknown TIMEZONE: {value}") from exc
        return value

    @model_validator(mode="after")
    def _ensure_encryption_key(self) -> Settings:
        if not self.encryption_key:
            if self.plaid_env == "production":
                raise ValueError(
                    "ENCRYPTION_KEY must be set when PLAID_ENV=production. "
                    "Generate one with `finance generate-key`."
                )
            self.encryption_key = Fernet.generate_key().decode("ascii")
            logger.warning(
                "ENCRYPTION_KEY not set; generated an ephemeral key for this process. "
                "Set ENCRYPTION_KEY in .env to persist encrypted Plaid tokens across restarts."
            )
        else:
            try:
                Fernet(self.encryption_key.encode("ascii"))
            except Exception as exc:
                raise ValueError(
                    "ENCRYPTION_KEY is not a valid Fernet key. "
                    "Generate one with `finance generate-key`."
                ) from exc
        return self

    @property
    def plaid_configured(self) -> bool:
        """Return True when Plaid credentials are present."""
        return bool(self.plaid_client_id and self.plaid_secret)
