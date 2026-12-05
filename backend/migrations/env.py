import asyncio

from alembic import context
from alembic.util import CommandError
from asyncpg import PostgresError
from pydantic import ValidationError
from sqlalchemy import Connection
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import Settings


def migrate(connection: Connection) -> None:
    context.configure(connection=connection)
    with context.begin_transaction():
        context.run_migrations()


async def run_online() -> None:
    try:
        settings = Settings()
    except ValidationError as error:
        raise CommandError(f"Invalid PostgreSQL settings.\n{error}") from None

    engine = create_async_engine(
        settings.database_url,
        poolclass=NullPool,
        hide_parameters=True,
        connect_args={"timeout": 5},
    )
    try:
        try:
            connection = await engine.connect()
        except (OSError, PostgresError, SQLAlchemyError):
            raise CommandError(
                "Could not connect to PostgreSQL to run migrations. "
                "Check the database settings and PostgreSQL availability."
            ) from None

        try:
            await connection.run_sync(migrate)
        except (DBAPIError, PostgresError):
            raise CommandError(
                "PostgreSQL could not apply the migration. "
                "Check the migration role's permissions and the required extensions."
            ) from None
        finally:
            await connection.close()
    finally:
        await engine.dispose()


if context.is_offline_mode():
    context.configure(dialect_name="postgresql", literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()
else:
    asyncio.run(run_online())
