"""Application configuration loaded from environment variables."""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Typed runtime settings for the AI Reliability Gateway."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    gemini_api_key: str = ""
    gemini_fast_model: str = "gemini-3.5-flash-lite"
    gemini_strong_model: str = "gemini-3.8-flash"
    gemini_embedding_model: str = "gemini-embedding-001"
    embedding_backend: Literal["local", "gemini"] = "local"

    sqlite_db_path: Path = Path("data/business.db")
    semantic_cache_threshold: float = 0.92
    request_timeout_seconds: float = 20.0
    chunk_max_chars: int = 900
    chunk_overlap_chars: int = 120

    # Week 3 Agent & Private MCP Security Settings
    mcp_auth_token: str = "dev-local-mcp-token-change-me"
    mcp_rate_limit_per_minute: int = 10
    agent_max_steps: int = 4
    agent_max_session_tokens: int = 6000

    # Week 4 Observability (OpenTelemetry + optional Langfuse Cloud/Self-Hosted)
    release_version: str = "0.4.0"
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    langfuse_host: str = "https://cloud.langfuse.com"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached application settings."""
    return Settings()
