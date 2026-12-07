from datetime import datetime, timedelta
from hashlib import sha256
from uuid import UUID, uuid4

import jwt

ACCESS_TOKEN_SECONDS = 900
ACCESS_TOKEN_ALGORITHM = "HS256"
ACCESS_TOKEN_ISSUER = "argus"
ACCESS_TOKEN_AUDIENCE = "argus-api"


def issue_access_token(user_id: UUID, signing_key: bytes, now: datetime) -> str:
    return jwt.encode(
        {
            "sub": str(user_id),
            "iss": ACCESS_TOKEN_ISSUER,
            "aud": ACCESS_TOKEN_AUDIENCE,
            "iat": now,
            "exp": now + timedelta(seconds=ACCESS_TOKEN_SECONDS),
            "jti": str(uuid4()),
        },
        signing_key,
        algorithm=ACCESS_TOKEN_ALGORITHM,
    )


def access_token_subject(token: str, signing_key: bytes) -> UUID | None:
    try:
        claims = jwt.decode(
            token,
            signing_key,
            algorithms=[ACCESS_TOKEN_ALGORITHM],
            issuer=ACCESS_TOKEN_ISSUER,
            audience=ACCESS_TOKEN_AUDIENCE,
            options={
                "require": ["sub", "iss", "aud", "iat", "exp"],
                "strict_aud": True,
            },
        )
        if type(claims["iat"]) is not int or type(claims["exp"]) is not int:
            return None
        return UUID(claims["sub"])
    except (jwt.InvalidTokenError, ValueError, TypeError, OverflowError):
        return None


def refresh_token_digest(token: str) -> bytes:
    return sha256(token.encode()).digest()
