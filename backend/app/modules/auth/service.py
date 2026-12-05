from anyio import CapacityLimiter, to_thread
from argon2 import PasswordHasher
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.users.service import create_account

MAX_CONCURRENT_PASSWORD_OPERATIONS = 2
password_hasher = PasswordHasher()


async def register_user(
    session: AsyncSession, email: str, password: SecretStr, limiter: CapacityLimiter
) -> bool:
    password_hash = await to_thread.run_sync(
        password_hasher.hash, password.get_secret_value(), limiter=limiter
    )
    return await create_account(session, email, password_hash)
