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
