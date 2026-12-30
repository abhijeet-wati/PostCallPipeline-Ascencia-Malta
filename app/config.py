"""Runtime settings, loaded from environment variables / .env."""
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env", env_file_encoding="utf-8", extra="ignore"
    )

    # Wati
    wati_api_base_url: str = "https://live-mt-server.wati.io"
    wati_api_token: str = ""

    # OpenAI
    openai_api_key: str = ""
    # Leave empty for api.openai.com; set for an OpenAI-compatible gateway
    openai_base_url: str = ""
    openai_model: str = "gpt-4.1-mini"
    openai_timeout_seconds: float = 120

    # Waiting for the transcript/summary to be ready
    initial_delay_seconds: float = 60
    poll_interval_seconds: float = 30
    max_poll_attempts: int = 10
    http_timeout_seconds: float = 30

    # Optional: if set, the webhook must send this value in the X-Webhook-Secret header
    webhook_secret: str = ""
    # Optional: whsec_... signing secret. Signatures are checked and logged, not enforced (yet).
    webhook_signing_secret: str = ""

    # Phone lookup in Wati's call history: minutes added either side of the call, and max pages of 100
    call_lookup_window_minutes: float = 10
    call_lookup_max_pages: int = 5

    # Customer lead API (push each analysed call). Leave LEAD_API_URL empty to skip.
    lead_api_url: str = ""
    lead_api_key: str = ""
    lead_api_timeout_seconds: float = 20
    lead_api_max_attempts: int = 3
    lead_api_retry_seconds: float = 5

    # Output
    log_file: Path = PROJECT_ROOT / "logs" / "pipeline.log"
    results_file: Path = PROJECT_ROOT / "output" / "results.jsonl"
    raw_webhook_file: Path = PROJECT_ROOT / "logs" / "webhooks_raw.jsonl"
    log_level: str = "INFO"


@lru_cache
def get_settings() -> Settings:
    return Settings()