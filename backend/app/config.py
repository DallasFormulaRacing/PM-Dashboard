from functools import lru_cache

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://pm:pm@localhost:5432/pm_dashboard"
    redis_url: str = "redis://localhost:6379/0"

    discord_bot_token: SecretStr = SecretStr("")
    discord_client_id: str = ""
    discord_client_secret: SecretStr = SecretStr("")
    discord_api_base: str = "https://discord.com/api/v10"
    discord_user_agent_url: str = "https://github.com/pm-dashboard"
    discord_timeout_seconds: float = 10.0

    # Login (DFR OAuth) and API tokens. Empty defaults so the worker and tests can build Settings
    # without them; security.py refuses to sign or verify a token while JWT_SECRET is empty.
    # Field names are upper-case on purpose: auth.py reads settings.DFR_*, and env lookup is case-insensitive.
    jwt_secret: SecretStr = SecretStr("")
    DFR_AUTH_URL: str = ""
    DFR_TOKEN_URL: str = ""
    DFR_USERINFO_URL: str = ""
    DFR_CLIENT_ID: str = ""
    DFR_CLIENT_SECRET: SecretStr = SecretStr("")
    DFR_REDIRECT_URI: str = ""
    # Full URL of the frontend page that receives our token after login (see auth.py /auth/callback).
    # Empty by default so the worker and tests start; the callback answers 500 until it is set.
    FRONTEND_LOGIN_REDIRECT_URL: str = ""

    frontend_base_url: str = "http://localhost:5173"
    frontend_origins: list[str] = ["http://localhost:5173"]

    use_webhooks: bool = True
    webhook_name: str = "PM Dashboard"

    # Delivery policy (see "Reliability" in the design doc).
    max_attempts: int = 5
    backoff_seconds: list[int] = [10, 30, 120, 600, 1800]
    # Delays up to this long are scheduled with a Celery countdown; longer ones wait for the sweeper.
    max_countdown_seconds: int = 60
    stuck_after_seconds: int = 300
    sweep_interval_seconds: int = 30
    sweep_grace_seconds: int = 60
    sweep_batch_size: int = 500
    deliver_rate_limit: str = "10/s"

    # Long-note handling. Summaries are design-only for now: no LLM is called.
    summary_threshold_chars: int = 1500

    # One DATABASE_URL serves both engines: the API's async engine (asyncpg) and the sync one used by
    # the worker, the CLI and alembic (psycopg). Whatever driver the URL names is swapped as needed.
    @property
    def sync_database_url(self) -> str:
        return _with_driver(self.database_url, "postgresql+psycopg")

    @property
    def async_database_url(self) -> str:
        return _with_driver(self.database_url, "postgresql+asyncpg")


def _with_driver(url: str, driver: str) -> str:
    parsed = make_url(url)
    if not parsed.drivername.startswith("postgres"):
        return url  # e.g. sqlite in tests: leave alone
    return parsed.set(drivername=driver).render_as_string(hide_password=False)


@lru_cache
def get_settings() -> Settings:
    return Settings()
