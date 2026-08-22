from functools import lru_cache
from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # LLM — provider-neutral. Anything init_chat_model supports works here.
    finance_llm_provider: str = "anthropic"
    finance_llm_model: str = "claude-opus-5"
    finance_llm_temperature: float = 0.0

    # Auth — single-user bearer token; the API refuses to serve without it.
    finance_api_token: str = ""

    # Storage
    finance_db_url: str = "sqlite:///./data/finance.db"
    finance_upload_dir: Path = Path("./data/uploads")

    # Push
    firebase_credentials_file: Path | None = None

    # Reminders
    finance_reminder_days: str = "5,1,0"
    finance_reminder_hour: int = 9
    finance_reminder_minute: int = 0
    finance_timezone: str = "Asia/Kolkata"

    finance_currency: str = "INR"

    @field_validator("firebase_credentials_file", mode="before")
    @classmethod
    def _blank_path_is_none(cls, v):
        """An empty env var must mean 'unset', not Path('.')."""
        if isinstance(v, str) and not v.strip():
            return None
        return v

    @property
    def reminder_offsets(self) -> list[int]:
        return sorted(
            {int(p) for p in self.finance_reminder_days.split(",") if p.strip()},
            reverse=True,
        )


@lru_cache
def get_settings() -> Settings:
    s = Settings()
    s.finance_upload_dir.mkdir(parents=True, exist_ok=True)
    return s
