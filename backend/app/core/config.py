from pathlib import Path
from re import fullmatch
from typing import Annotated

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL

NonEmptyValue = Annotated[str, Field(min_length=1, pattern=r"^[^\x00]+$")]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parents[2] / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    postgres_db: NonEmptyValue
    postgres_user: NonEmptyValue
    postgres_password: Annotated[SecretStr, Field(min_length=1)]
    postgres_host: Annotated[str, Field(pattern=r"^[^\s\x00]+$")] = "127.0.0.1"
    postgres_port: Annotated[int, Field(ge=1, le=65535)] = 5432
    argus_test_db: NonEmptyValue | None = None

    @property
    def database_url(self) -> URL:
        return URL.create(
            "postgresql+asyncpg",
            username=self.postgres_user,
            password=self.postgres_password.get_secret_value(),
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_db,
        )


class APISettings(Settings):
    argus_jwt_secret: SecretStr

    @field_validator("argus_jwt_secret")
    @classmethod
    def validate_signing_secret(cls, secret: SecretStr) -> SecretStr:
        if not fullmatch(r"(?:[0-9a-fA-F]{2}){32,}", secret.get_secret_value()):
            raise ValueError("Expected at least 32 bytes encoded as hexadecimal")
        return secret
