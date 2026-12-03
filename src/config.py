from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


ENV_FILE = Path(__file__).resolve().parents[1] / ".env"


class AppSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ENV_FILE, extra="ignore", hide_input_in_errors=True,
    )

    telegram_bot_token: SecretStr
    database_url: SecretStr
    owner_telegram_id: int | None = Field(default=None, gt=0)
    reminders_enabled: bool = True
    reminders_hour_msk: int = Field(default=9, ge=0, le=23)
    bank_simulation_enabled: bool = False
    bank_poll_seconds: float = Field(default=10.0, ge=1, le=300)
    app_env: str = "development"
    bot_open_test_mode: bool = False
    google_application_credentials: Path = Path("secrets/google-service-account.json")
    google_drive_folder_id: str = ""
    google_drive_auth_mode: Literal["service_account", "oauth"] = "service_account"
    google_drive_oauth_client_file: Path = Path("secrets/google-drive-oauth-client.json")
    google_drive_oauth_token_file: Path = Path("secrets/google-drive-token.json")
    google_drive_sync_enabled: bool = True
    google_sheets_spreadsheet_id: str = ""
    google_sheets_worksheet_name: str | None = None
    google_sheets_mock: bool = False
    google_sheets_sync_enabled: bool = True
    google_sheets_overview_enabled: bool = True
    google_sheets_sync_poll_seconds: float = Field(default=5.0, ge=1, le=300)
    google_sheets_sync_max_attempts: int = Field(default=8, ge=1, le=100)
    act_template_path: str | None = None
    upd_template_path: str | None = None
    contract_template_path: str | None = None
    pdf_font_path: str | None = None
    libreoffice_path: str | None = None

    @property
    def google_credentials_path(self) -> Path:
        path = self.google_application_credentials
        return path if path.is_absolute() else ENV_FILE.parent / path

    @property
    def google_drive_oauth_client_path(self) -> Path:
        path = self.google_drive_oauth_client_file
        return path if path.is_absolute() else ENV_FILE.parent / path

    @property
    def google_drive_oauth_token_path(self) -> Path:
        path = self.google_drive_oauth_token_file
        return path if path.is_absolute() else ENV_FILE.parent / path

    @field_validator("owner_telegram_id", mode="before")
    @classmethod
    def empty_owner(cls, value):
        return None if value == "" else value

    @model_validator(mode="after")
    def validate_mode(self):
        if self.bot_open_test_mode and self.app_env != "development":
            raise ValueError("BOT_OPEN_TEST_MODE допустим только при APP_ENV=development")
        if not self.bot_open_test_mode and self.owner_telegram_id is None:
            raise ValueError("Задайте числовой OWNER_TELEGRAM_ID")
        return self
