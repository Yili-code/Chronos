from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", env_prefix="CHRONOS_",
        env_ignore_empty=True, extra="ignore",
    )

    telegram_bot_token: str = ""
    telegram_webhook_secret: str = ""
    telegram_chat_id: int | None = None
    public_base_url: str = ""
    scheduler_secret: str = ""
    assignment_scan_job: str = Field(default="", pattern=r"^(?:[a-z][a-z0-9-]{0,62})?$")
    assignment_scan_project: str = Field(default="", pattern=r"^(?:[a-z][a-z0-9-]{4,62})?$")
    assignment_scan_region: str = Field(default="asia-east1", pattern=r"^[a-z]+-[a-z]+[0-9]$")
    enable_internal_scheduler: bool = True
    enable_study_tracking: bool = False
    enable_gmail: bool = False
    enable_learning_calendar: bool = False
    learning_auto_accept: bool = True
    calendar_client_id: str = Field(default="", repr=False)
    calendar_client_secret: str = Field(default="", repr=False)
    calendar_refresh_token: str = Field(default="", repr=False)
    calendar_account: str = ""
    calendar_id: str = "primary"
    calendar_busy_ids: str = "primary"
    task_list_calendar_days: int = Field(default=15, ge=1)
    calendar_task_sync_hours: int = Field(default=6, ge=1)
    google_maps_routes_api_key: str = ""
    mail_event_default_origin: str = "奇浩聚會所"
    learning_enabled_since: str = ""
    learning_start_hour: int = Field(default=9, ge=0, le=20)
    learning_end_hour: int = Field(default=21, ge=1, le=24)
    learning_minutes: int = Field(default=90, ge=15, le=180)
    learning_daily_minutes: int = Field(default=540, ge=90, le=720)
    learning_class_preparation_minutes: int = Field(default=30, ge=0, le=120)
    gmail_client_id: str = ""
    gmail_client_secret: str = ""
    gmail_refresh_token: str = ""
    gmail_account: str = ""
    gmail_discard_account_security_after: int = Field(default=0, ge=0)
    gmail_keep_senders: str = ""  # Comma-separated exact addresses or @domains.
    gmail_max_messages: int = Field(default=100, ge=1, le=500)
    gmail_first_layer_screening: bool = True
    database_path: Path = Path("chronos.db")
    database_backend: Literal["sqlite", "firestore"] = "sqlite"
    firestore_project_id: str = ""
    firestore_database: str = "(default)"
    firestore_collection_prefix: str = "chronos"
    gemini_api_base: str = "https://generativelanguage.googleapis.com/v1beta"
    gemini_api_key: str = Field(default="", repr=False)
    gemini_api_key_secondary: str = Field(default="", repr=False)
    gemini_key_cooldown_seconds: float = Field(default=60, ge=1, le=86400)
    gemini_model: str = "gemini-3.5-flash-lite"
    ai_timeout: float = Field(default=30, gt=0)
    timezone: str = Field(default="Asia/Taipei")
    release_sha: str = ""
    tronclass_username: str = Field(default="", repr=False)
    tronclass_password: str = Field(default="", repr=False)
    tronclass_excluded_course_ids: str = ""

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


settings = Settings()
