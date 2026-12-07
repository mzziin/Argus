from typing import Annotated, Literal
from unicodedata import normalize

from email_validator import EmailNotValidError, validate_email
from pydantic import BaseModel, Field, SecretStr, field_validator

from app.modules.auth.tokens import ACCESS_TOKEN_SECONDS


class CredentialsRequest(BaseModel):
    email: str
    password: Annotated[SecretStr, Field(min_length=15, max_length=128)]

    @field_validator("email")
    @classmethod
    def canonicalize_email(cls, email: str) -> str:
        try:
            address = validate_email(email.strip(), check_deliverability=False)
        except EmailNotValidError:
            raise ValueError("Invalid email address") from None
        return normalize("NFC", address.normalized.casefold())


class RegistrationRequest(CredentialsRequest):
    pass


class RefreshRequest(BaseModel):
    refresh_token: SecretStr


class TokenPair(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int = ACCESS_TOKEN_SECONDS
    refresh_token: str
