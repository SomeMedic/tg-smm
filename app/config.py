"""Validated runtime configuration; secrets stay outside the database."""

import re
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    database_url: str = "postgresql+asyncpg://tg_smm:local_test_password@localhost:55432/tg_smm"
    bot_token: SecretStr = SecretStr("")
    admin_ids: list[int] = Field(default_factory=list)
    environment: Literal["development", "test", "production"] = "development"
    recovery_mode: Literal["off", "read_only"] = "off"
    report_timezone: str = "Europe/Moscow"
    one_x_panel_key: SecretStr = SecretStr("")
    soc_proof_key: SecretStr = SecretStr("")
    smm_main_key: SecretStr = SecretStr("")
    prm4u_key: SecretStr = SecretStr("")
    one_x_panel_account_ref: str = "primary"
    soc_proof_account_ref: str = "primary"
    smm_main_account_ref: str = "primary"
    prm4u_account_ref: str = "primary"
    provider_rps: float = Field(default=1, gt=0, le=20)
    provider_timeout: float = Field(default=30, gt=0, le=120)
    consent_ttl_hours: int = Field(default=24, ge=1, le=168)
    status_interval_seconds: int = Field(default=300, ge=30)
    catalog_interval_seconds: int = Field(default=900, ge=60)
    max_batch_rows: int = Field(default=1000, ge=1, le=1000)

    @field_validator(
        "one_x_panel_account_ref",
        "soc_proof_account_ref",
        "smm_main_account_ref",
        "prm4u_account_ref",
    )
    @classmethod
    def valid_account_ref(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", value):
            raise ValueError(
                "Account reference must be 1..100 letters, digits, dot, underscore or hyphen"
            )
        return value

    @field_validator("report_timezone")
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        ZoneInfo(value)
        return value

    @property
    def provider_keys(self) -> dict[str, str]:
        return {
            key: getattr(self, f"{key}_key").get_secret_value()
            for key in ("one_x_panel", "soc_proof", "smm_main", "prm4u")
            if getattr(self, f"{key}_key").get_secret_value()
        }

    @property
    def provider_account_refs(self) -> dict[str, str]:
        return {
            key: getattr(self, f"{key}_account_ref")
            for key in ("one_x_panel", "soc_proof", "smm_main", "prm4u")
        }

    @property
    def read_only(self) -> bool:
        return self.recovery_mode == "read_only"
