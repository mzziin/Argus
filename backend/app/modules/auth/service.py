from datetime import UTC, datetime, timedelta
from secrets import token_urlsafe
from uuid import UUID

from anyio import CapacityLimiter, to_thread
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from pydantic import SecretStr
from sqlalchemy import select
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
    tokens = _issue_token_pair(user_id, signing_key, now)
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
                digest=refresh_token_digest(tokens.refresh_token), session_id=device.id
            )
        )
    return tokens


async def rotate_refresh_token(
    session: AsyncSession, presented_token: SecretStr, signing_key: bytes
) -> TokenPair | None:
    digest = refresh_token_digest(presented_token.get_secret_value())
    async with session.begin():
        device = await _lock_device(session, digest)
        if device is None:
            return None

        # At READ COMMITTED this read sees any rotation committed while the lock was pending.
        token = await session.get(RefreshToken, digest)
        now = datetime.now(UTC)
        if token is None or not _can_renew(device, now):
            return None
        if token.consumed_at is not None:
            device.revoked_at = now
            return None

        token.consumed_at = now
        device.inactivity_expires_at = min(
            now + REFRESH_INACTIVITY, device.absolute_expires_at
        )
        # Free the unique current-token slot before inserting the successor.
        await session.flush()
        tokens = _issue_token_pair(device.user_id, signing_key, now)
        session.add(
            RefreshToken(
                digest=refresh_token_digest(tokens.refresh_token), session_id=device.id
            )
        )
    return tokens


async def logout_device(session: AsyncSession, presented_token: SecretStr) -> None:
    digest = refresh_token_digest(presented_token.get_secret_value())
    async with session.begin():
        device = await _lock_device(session, digest)
        now = datetime.now(UTC)
        if device is not None and _can_renew(device, now):
            device.revoked_at = now


async def _lock_device(session: AsyncSession, digest: bytes) -> RefreshSession | None:
    session_id = (
        select(RefreshToken.session_id)
        .where(RefreshToken.digest == digest)
        .scalar_subquery()
    )
    return await session.scalar(
        select(RefreshSession).where(RefreshSession.id == session_id).with_for_update()
    )


def _can_renew(device: RefreshSession, now: datetime) -> bool:
    return device.revoked_at is None and now < min(
        device.absolute_expires_at, device.inactivity_expires_at
    )


def _issue_token_pair(user_id: UUID, signing_key: bytes, now: datetime) -> TokenPair:
    return TokenPair(
        access_token=issue_access_token(user_id, signing_key, now),
        refresh_token=token_urlsafe(32),
    )
