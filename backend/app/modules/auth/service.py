from datetime import UTC, datetime, timedelta
from secrets import token_urlsafe

from anyio import CapacityLimiter, to_thread
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.models import RefreshSession, RefreshToken
from app.modules.auth.schemas import CredentialsRequest, TokenPair
from app.modules.auth.tokens import issue_access_token, refresh_token_digest
from app.modules.users.service import create_account, get_credentials

MAX_CONCURRENT_PASSWORD_OPERATIONS = 2
REFRESH_INACTIVITY = timedelta(days=30)
REFRESH_LIFETIME = timedelta(days=365)
password_hasher = PasswordHasher()


async def create_dummy_hash(limiter: CapacityLimiter) -> str:
    return await to_thread.run_sync(
        password_hasher.hash, token_urlsafe(32), limiter=limiter
    )


async def register_user(
    session: AsyncSession, email: str, password: SecretStr, limiter: CapacityLimiter
) -> bool:
    password_hash = await to_thread.run_sync(
        password_hasher.hash, password.get_secret_value(), limiter=limiter
    )
    return await create_account(session, email, password_hash)


async def login_user(
    session: AsyncSession,
    credentials: CredentialsRequest,
    limiter: CapacityLimiter,
    dummy_hash: str,
    signing_key: bytes,
) -> TokenPair | None:
    user = await get_credentials(session, credentials.email)
    password_hash = user[1] if user is not None else dummy_hash
    try:
        await to_thread.run_sync(
            password_hasher.verify,
            password_hash,
            credentials.password.get_secret_value(),
            limiter=limiter,
        )
    except VerifyMismatchError:
        return None
    if user is None:
        return None

    user_id, _ = user
    now = datetime.now(UTC)
    refresh_token = token_urlsafe(32)
    tokens = TokenPair(
        access_token=issue_access_token(user_id, signing_key, now),
        refresh_token=refresh_token,
    )
    async with session.begin():
        device = RefreshSession(
            user_id=user_id,
            absolute_expires_at=now + REFRESH_LIFETIME,
            inactivity_expires_at=now + REFRESH_INACTIVITY,
        )
        session.add(device)
        await session.flush()
        session.add(
            RefreshToken(
                digest=refresh_token_digest(refresh_token), session_id=device.id
            )
        )
    return tokens
