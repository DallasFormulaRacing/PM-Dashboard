"""Environment-based application configuration."""

import json
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from sqlalchemy import URL

from app.connectors.notion_properties import NotionSourcePolicy

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    """Runtime settings loaded from environment variables or the root .env."""

    database_url: str | None = Field(default=None, validation_alias="DATABASE_URL")
    postgres_db: str = Field(default="f1rag_local", validation_alias="POSTGRES_DB")
    postgres_user: str = Field(default="f1rag_app", validation_alias="POSTGRES_USER")
    postgres_password: str = Field(default="", validation_alias="POSTGRES_PASSWORD")
    postgres_host: str = Field(default="localhost", validation_alias="POSTGRES_HOST")
    postgres_port: int = Field(default=5433, validation_alias="POSTGRES_PORT")
    notion_api_token: SecretStr | None = Field(
        default=None,
        validation_alias="NOTION_API_TOKEN",
    )
    notion_api_version: str = Field(
        default="2026-03-11",
        validation_alias="NOTION_API_VERSION",
    )
    notion_allowed_page_ids: list[str] = Field(
        default_factory=list,
        validation_alias="NOTION_ALLOWED_PAGE_IDS",
    )
    notion_allowed_data_source_ids: list[str] = Field(
        default_factory=list,
        validation_alias="NOTION_ALLOWED_DATA_SOURCE_IDS",
    )
    notion_source_policies: dict[str, NotionSourcePolicy] = Field(
        default_factory=dict,
        validation_alias="NOTION_SOURCE_POLICIES",
    )

    box_auth_mode: Literal["developer_token", "oauth"] | None = Field(
        default=None,
        validation_alias="BOX_AUTH_MODE",
    )
    box_account_label: str | None = Field(default=None, validation_alias="BOX_ACCOUNT_LABEL")
    box_developer_token: SecretStr | None = Field(
        default=None,
        validation_alias="BOX_DEVELOPER_TOKEN",
    )
    box_client_id: str | None = Field(default=None, validation_alias="BOX_CLIENT_ID")
    box_client_secret: SecretStr | None = Field(
        default=None,
        validation_alias="BOX_CLIENT_SECRET",
    )
    box_oauth_redirect_uri: str = Field(
        default="http://localhost:8765/callback",
        validation_alias="BOX_OAUTH_REDIRECT_URI",
    )
    box_oauth_token_path: Path = Field(
        default=REPOSITORY_ROOT / "backend" / ".local" / "box_oauth_tokens.json",
        validation_alias="BOX_OAUTH_TOKEN_PATH",
    )
    # Comma-separated in .env (e.g. 123,456); JSON lists are also accepted.
    box_allowed_file_ids: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        validation_alias="BOX_ALLOWED_FILE_IDS",
    )
    box_allowed_extensions: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["pdf", "docx", "md", "txt"],
        validation_alias="BOX_ALLOWED_EXTENSIONS",
    )
    box_max_file_bytes: int = Field(
        default=25 * 1024 * 1024,
        gt=0,
        validation_alias="BOX_MAX_FILE_BYTES",
    )
    box_request_timeout_seconds: float = Field(
        default=30.0,
        gt=0,
        validation_alias="BOX_REQUEST_TIMEOUT_SECONDS",
    )

    # --- Model providers (see docs/rag-implementation-plan.md §3) ---
    # Gemini free tier: Google may use free-tier inputs to improve its products (accepted
    # by the user for testing, 2026-12-10). Use a paid key before real production use.
    gemini_api_key: SecretStr | None = Field(default=None, validation_alias="GEMINI_API_KEY")
    gemini_api_base_url: str = Field(
        default="https://generativelanguage.googleapis.com/v1beta",
        validation_alias="GEMINI_API_BASE_URL",
    )
    gemini_requests_per_minute: int = Field(
        default=60, gt=0, validation_alias="GEMINI_REQUESTS_PER_MINUTE",
    )
    model_request_timeout_seconds: float = Field(
        default=60.0, gt=0, validation_alias="MODEL_REQUEST_TIMEOUT_SECONDS",
    )
    embedding_provider: Literal["gemini", "fake"] = Field(
        default="gemini", validation_alias="EMBEDDING_PROVIDER",
    )
    embedding_model: str = Field(
        default="gemini-embedding-001", validation_alias="EMBEDDING_MODEL",
    )
    # Must equal the rag.chunks.embedding column dimension (VECTOR(1536)).
    embedding_dimensions: int = Field(default=1536, gt=0, validation_alias="EMBEDDING_DIMENSIONS")
    llm_provider: Literal["gemini", "fake"] = Field(default="gemini", validation_alias="LLM_PROVIDER")
    llm_model: str = Field(default="gemini-3.5-flash", validation_alias="LLM_MODEL")
    # Tried in order when the primary model returns 429/503 (free tier is often overloaded).
    llm_fallback_models: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["gemini-3.5-flash-lite"],
        validation_alias="LLM_FALLBACK_MODELS",
    )
    llm_router_model: str = Field(
        default="gemini-3.5-flash-lite", validation_alias="LLM_ROUTER_MODEL",
    )
    llm_judge_model: str = Field(default="gemini-3.5-flash", validation_alias="LLM_JUDGE_MODEL")

    # --- Retrieval / generation ---
    retrieval_mode: Literal["dense", "hybrid", "hybrid_listing"] = Field(
        default="hybrid_listing", validation_alias="RETRIEVAL_MODE",
    )
    retrieval_top_k: int = Field(default=8, gt=0, validation_alias="RETRIEVAL_TOP_K")
    retrieval_candidates: int = Field(default=30, gt=0, validation_alias="RETRIEVAL_CANDIDATES")
    rrf_k: int = Field(default=60, gt=0, validation_alias="RRF_K")
    max_chunks_per_document: int = Field(
        default=3, gt=0, validation_alias="MAX_CHUNKS_PER_DOCUMENT",
    )
    listing_max_records: int = Field(default=40, gt=0, validation_alias="LISTING_MAX_RECORDS")
    evidence_token_budget: int = Field(
        default=6000, gt=0, validation_alias="EVIDENCE_TOKEN_BUDGET",
    )
    stale_after_days: int = Field(default=180, gt=0, validation_alias="STALE_AFTER_DAYS")

    # --- API ---
    ask_timeout_seconds: float = Field(default=150.0, gt=0, validation_alias="ASK_TIMEOUT_SECONDS")
    # Protects /search and /documents. Unset => those routes are disabled (403).
    admin_api_key: SecretStr | None = Field(default=None, validation_alias="ADMIN_API_KEY")
    max_question_chars: int = Field(default=2000, gt=0, validation_alias="MAX_QUESTION_CHARS")

    @field_validator(
        "box_allowed_file_ids", "box_allowed_extensions", "llm_fallback_models", mode="before",
    )
    @classmethod
    def split_comma_list(cls, value: object) -> object:
        """Accept `a,b,c` or a JSON list; blank entries are dropped."""

        if isinstance(value, str):
            stripped = value.strip()
            if stripped.startswith("["):
                return json.loads(stripped)
            return [part.strip() for part in stripped.split(",") if part.strip()]
        return value

    model_config = SettingsConfigDict(
        env_file=REPOSITORY_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @property
    def sqlalchemy_database_url(self) -> str:
        """Return a Psycopg SQLAlchemy URL without manual URL escaping."""

        if self.database_url:
            return self.database_url

        return URL.create(
            drivername="postgresql+psycopg",
            username=self.postgres_user,
            password=self.postgres_password,
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_db,
        ).render_as_string(hide_password=False)


@lru_cache
def get_settings() -> Settings:
    """Return one settings object per process."""

    return Settings()
