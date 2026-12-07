from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.users.models import User


async def create_account(session: AsyncSession, email: str, password_hash: str) -> bool:
    statement = (
        insert(User)
        .values(email=email, password_hash=password_hash)
        .on_conflict_do_nothing(constraint="uq_users_email")
        .returning(User.id)
    )
    async with session.begin():
        user_id = await session.scalar(statement)
    return user_id is not None


from uuid import UUID

from sqlalchemy import select


async def get_credentials(session: AsyncSession, email: str) -> tuple[UUID, str] | None:
    async with session.begin():
        result = await session.execute(
            select(User.id, User.password_hash).where(User.email == email)
        )
        credentials = result.one_or_none()
    if credentials is None:
        return None
    return credentials.id, credentials.password_hash


async def get_account(session: AsyncSession, user_id: UUID) -> User | None:
    return await session.get(User, user_id)
