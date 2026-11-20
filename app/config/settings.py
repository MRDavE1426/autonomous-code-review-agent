"""Configuration management: environment variables, validation, safe logging."""

from __future__ import annotations

import logging
import os
from functools import lru_cache
from typing import List, Literal

from dotenv import load_dotenv
from pydantic import BaseModel, Field, field_validator

VALID_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}


class ConfigurationError(RuntimeError):
    """Raised when mandatory configuration is missing or invalid."""


class Settings(BaseModel):
    github_token: str = ""
    github_webhook_secret: str = ""
    openai_api_key: str = ""
    openai_model: str = "gpt-4o-mini"
    database_path: str = "data/reviews.db"
    log_level: str = "INFO"
    max_review_iterations: int = Field(default=3, ge=1, le=20)
    max_refactor_retries: int = Field(default=2, ge=0, le=10)
    max_file_bytes: int = Field(default=200_000, ge=1_000)
    linter_timeout_seconds: int = Field(default=30, ge=1, le=300)
    sandbox_mode: Literal["local", "docker"] = "local"
    sandbox_image: str = "code-review-sandbox:latest"
    allowed_reviewers: List[str] = Field(default_factory=list)
    agent_bot_login: str = ""
    github_api_url: str = "https://api.github.com"
    llm_timeout_seconds: int = Field(default=60, ge=5, le=600)
    review_api_token: str = ""
    allow_unsigned_webhooks: bool = False
    lint_max_line_length: int = Field(default=88, ge=40, le=200)

    @field_validator("log_level")
    @classmethod
    def _check_level(cls, value: str) -> str:
        value = value.upper().strip()
        if value not in VALID_LOG_LEVELS:
            raise ValueError(f"LOG_LEVEL must be one of {sorted(VALID_LOG_LEVELS)}")
        return value

    @field_validator("github_api_url")
    @classmethod
    def _strip_slash(cls, value: str) -> str:
        return value.rstrip("/")

    def missing_required(self) -> List[str]:
        """Names of mandatory variables that are not set."""
        required = {
            "GITHUB_TOKEN": self.github_token,
            "GITHUB_WEBHOOK_SECRET": self.github_webhook_secret,
            "OPENAI_API_KEY": self.openai_api_key,
        }
        return [name for name, value in required.items() if not value.strip()]

    def secret_values(self) -> List[str]:
        values = [
            self.github_token,
            self.github_webhook_secret,
            self.openai_api_key,
            self.review_api_token,
        ]
        return [v for v in values if v and len(v) >= 6]


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _build_settings() -> Settings:
    load_dotenv(override=False)
    reviewers = [r.strip() for r in _env("ALLOWED_REVIEWERS").split(",") if r.strip()]
    raw = {
        "github_token": _env("GITHUB_TOKEN"),
        "github_webhook_secret": _env("GITHUB_WEBHOOK_SECRET"),
        "openai_api_key": _env("OPENAI_API_KEY"),
        "openai_model": _env("OPENAI_MODEL", "gpt-4o-mini") or "gpt-4o-mini",
        "database_path": _env("DATABASE_PATH", "data/reviews.db") or "data/reviews.db",
        "log_level": _env("LOG_LEVEL", "INFO") or "INFO",
        "max_review_iterations": _env("MAX_REVIEW_ITERATIONS", "3") or "3",
        "max_refactor_retries": _env("MAX_REFACTOR_RETRIES", "2") or "2",
        "max_file_bytes": _env("MAX_FILE_BYTES", "200000") or "200000",
        "linter_timeout_seconds": _env("LINTER_TIMEOUT_SECONDS", "30") or "30",
        "sandbox_mode": _env("SANDBOX_MODE", "local") or "local",
        "sandbox_image": _env("SANDBOX_IMAGE", "code-review-sandbox:latest"),
        "allowed_reviewers": reviewers,
        "agent_bot_login": _env("AGENT_BOT_LOGIN"),
        "github_api_url": _env("GITHUB_API_URL", "https://api.github.com"),
        "llm_timeout_seconds": _env("LLM_TIMEOUT_SECONDS", "60") or "60",
        "review_api_token": _env("REVIEW_API_TOKEN"),
        "allow_unsigned_webhooks": _env("ALLOW_UNSIGNED_WEBHOOKS", "false").lower()
        in ("1", "true", "yes"),
        "lint_max_line_length": _env("LINT_MAX_LINE_LENGTH", "88") or "88",
    }
    try:
        return Settings(**raw)
    except Exception as exc:  # pydantic ValidationError -> clear message
        raise ConfigurationError(f"Invalid configuration: {exc}") from exc


@lru_cache
def get_settings() -> Settings:
    return _build_settings()


def reload_settings() -> Settings:
    get_settings.cache_clear()
    return get_settings()


class SecretRedactingFilter(logging.Filter):
    """Masks configured secrets so tokens never reach the logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        for secret in get_settings().secret_values():
            if secret in message:
                message = message.replace(secret, "***REDACTED***")
        record.msg, record.args = message, ()
        return True


def configure_logging() -> None:
    level = getattr(logging, get_settings().log_level, logging.INFO)
    root = logging.getLogger()
    root.setLevel(level)
    if not any(getattr(h, "_agent_handler", False) for h in root.handlers):
        handler = logging.StreamHandler()
        handler._agent_handler = True  # type: ignore[attr-defined]
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s"))
        handler.addFilter(SecretRedactingFilter())
        root.addHandler(handler)
    # httpx/urllib3 debug logs may include auth headers: keep them quiet.
    for noisy in ("httpx", "urllib3", "openai", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
