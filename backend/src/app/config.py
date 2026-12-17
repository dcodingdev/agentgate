"""Application configuration using Pydantic Settings."""

import json
from functools import lru_cache
from typing import Annotated, Any, List
# pyrefly: ignore[missing-import]
from pydantic import Field, field_validator, model_validator
# pyrefly: ignore[missing-import]
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    """Central configuration for AgentGate backend."""

    model_config = SettingsConfigDict(
        env_file=(".env", "backend/.env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Environment & Server settings
    env: str = Field(default="development", alias="ENV")
    fastapi_host: str = Field(default="0.0.0.0", alias="FASTAPI_HOST")
    fastapi_port: int = Field(default=8000, alias="FASTAPI_PORT")
    debug: bool = Field(default=False, alias="DEBUG")

    # CORS Settings (Accepts comma-separated list or JSON array)
    cors_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["*"], alias="CORS_ORIGINS"
    )

    # LLM Providers (Active Real Keys)
    gemini_api_key: str = Field(default="", alias="GEMINI_API_KEY")
    grok_api_key: str = Field(default="", alias="GROK_API_KEY")
    model_name: str = Field(default="gemini-flash-3.8", alias="MODEL_NAME")

    # Database & Persistence
    database_url: str = Field(
        default="postgresql://postgres:postgres@localhost:5433/agentgate",
        alias="DATABASE_URL",
    )
    postgres_user: str = Field(default="postgres", alias="POSTGRES_USER")
    postgres_password: str = Field(default="postgres", alias="POSTGRES_PASSWORD")
    postgres_db: str = Field(default="agentgate", alias="POSTGRES_DB")
    postgres_port: int = Field(default=5433, alias="POSTGRES_PORT")

    # Execution Sandbox (E2B)
    e2b_api_key: str = Field(default="", alias="E2B_API_KEY")
    e2b_template: str = Field(default="base", alias="E2B_TEMPLATE")

    # Tool Integrations
    github_token: str = Field(default="", alias="GITHUB_TOKEN")

    # Internal MCP server auth (protects /tools/mcp endpoint)
    mcp_internal_token: str = Field(default="", alias="MCP_INTERNAL_TOKEN")

    # Guardrails & Decision Thresholds
    allowed_repos: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["*"], alias="ALLOWED_REPOS"
    )
    max_retries: int = Field(default=3, alias="MAX_RETRIES")
    risk_threshold_high: float = Field(default=0.7, alias="RISK_THRESHOLD_HIGH")
    auto_approve_low_risk: bool = Field(default=False, alias="AUTO_APPROVE_LOW_RISK")

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _parse_cors_origins(cls, v: Any) -> list[str]:
        if isinstance(v, str):
            v = v.strip()
            if not v:
                return []
            if v.startswith("["):
                return json.loads(v)
            return [origin.strip() for origin in v.split(",") if origin.strip()]
        if isinstance(v, list):
            return [str(x).strip() for x in v if str(x).strip()]
        return ["*"]

    @field_validator("cors_origins", mode="after")
    @classmethod
    def _filter_cors_origins(cls, v: list[str]) -> list[str]:
        result: list[str] = []
        for entry in v:
            entry = entry.rstrip("/")
            if entry.startswith("https://") or entry.startswith("http://localhost"):
                result.append(entry)
        return result

    @field_validator("allowed_repos", mode="before")
    @classmethod
    def _parse_allowed_repos(cls, v: Any) -> list[str]:
        if isinstance(v, str):
            v = v.strip()
            if not v:
                return []
            if v.startswith("["):
                return json.loads(v)
            return [repo.strip() for repo in v.split(",") if repo.strip()]
        if isinstance(v, list):
            return [str(x).strip() for x in v if str(x).strip()]
        return ["*"]

    @field_validator("allowed_repos", mode="after")
    @classmethod
    def _normalize_allowed_repos(cls, v: list[str]) -> list[str]:
        result: list[str] = []
        for entry in v:
            entry = entry.strip().lower().rstrip("/")
            if entry == "*":
                result.append(entry)
                continue
            parts = entry.split("/")
            if len(parts) == 2 and parts[0] and parts[1]:
                result.append(entry)
        return result

    def is_repo_allowed(self, repo: str) -> bool:
        """Check if repository is allowed by guardrail rules."""
        if "*" in self.allowed_repos:
            return True
        return repo.strip().lower() in [r.strip().lower() for r in self.allowed_repos]

    @model_validator(mode="after")
    def _require_settings_in_production(self) -> "Settings":
        """Refuse to start in production without required safety settings."""
        if self.env == "production":
            if not self.mcp_internal_token.strip():
                raise ValueError(
                    "MCP_INTERNAL_TOKEN must be set when ENV=production to protect the /tools/mcp endpoint."
                )
            if not self.allowed_repos:
                raise ValueError(
                    "ALLOWED_REPOS must be set when ENV=production so the guardrail cannot silently allow everything."
                )
        return self


@lru_cache()
def get_settings() -> Settings:
    """Return cached application settings singleton."""
    return Settings()
