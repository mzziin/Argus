import asyncio
import logging
import os
import shutil
import stat
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from hashlib import sha256
from pathlib import Path
from re import fullmatch
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.modules.indexing import processor
from app.modules.indexing.models import IngestionAttempt
from app.modules.indexing.scan import FILE_POLICY_VERSION

MAX_PENDING = 8
ACTIVE_STATES = ("queued", "running")
INTERRUPTED_REASON = "Ingestion was interrupted"

logger = logging.getLogger(__name__)


class IngestionConflict(Exception):
    pass


class IngestionQueueFull(Exception):
    pass


async def completed_attempt(
    session: AsyncSession,
    branch_id: UUID,
    sha: str,
    policy_version: int,
    processing_version: int,
) -> IngestionAttempt | None:
    return await session.scalar(
        select(IngestionAttempt)
        .where(
            IngestionAttempt.branch_id == branch_id,
            IngestionAttempt.target_sha == sha,
            IngestionAttempt.policy_version == policy_version,
            IngestionAttempt.processing_version == processing_version,
            IngestionAttempt.state == "ingested",
        )
        .order_by(IngestionAttempt.id)
        .limit(1)
    )


class IngestionQueue:
    def __init__(self) -> None:
        self.pending: asyncio.Queue[UUID] = asyncio.Queue(MAX_PENDING)

    async def admit(
        self,
        session: AsyncSession,
        branch_id: UUID,
        sha: str,
        *,
        allow_new: bool = True,
    ) -> tuple[IngestionAttempt | None, bool]:
        """Called with the repository write lock through commit and enqueue."""
        completed = await completed_attempt(
            session, branch_id, sha, FILE_POLICY_VERSION, processor.PROCESSING_VERSION
        )
        if completed is not None:
            return completed, False
        active = await session.scalar(
            select(IngestionAttempt).where(
                IngestionAttempt.branch_id == branch_id,
                IngestionAttempt.state.in_(ACTIVE_STATES),
            )
        )
        if active is not None:
            if (
                active.target_sha,
                active.policy_version,
                active.processing_version,
            ) == (
                sha,
                FILE_POLICY_VERSION,
                processor.PROCESSING_VERSION,
            ):
                return active, False
            if allow_new:
                raise IngestionConflict

        if not allow_new:
            return None, False
        if self.pending.full():
            raise IngestionQueueFull

        attempt = IngestionAttempt(
            branch_id=branch_id,
            target_sha=sha,
            policy_version=FILE_POLICY_VERSION,
            processing_version=processor.PROCESSING_VERSION,
            state="queued",
            stage="queued",
        )
        session.add(attempt)
        await session.flush()
        return attempt, True

    def enqueue(self, ingestion_id: UUID) -> None:
        self.pending.put_nowait(ingestion_id)

    @asynccontextmanager
    async def lifespan(
        self,
        sessions: async_sessionmaker[AsyncSession],
        work_root: Path,
        ingest: Callable[[UUID], Awaitable[None]],
    ) -> AsyncIterator[None]:
        await asyncio.to_thread(recover_work_root, work_root)
        async with sessions.begin() as session:
            await session.execute(
                update(IngestionAttempt)
                .where(IngestionAttempt.state.in_(ACTIVE_STATES))
                .values(state="interrupted", failure_reason=INTERRUPTED_REASON)
            )
        consumer = asyncio.create_task(self._consume(sessions, ingest))
        try:
            yield
        finally:
            consumer.cancel()
            with suppress(asyncio.CancelledError):
                await consumer

    async def _consume(
        self,
        sessions: async_sessionmaker[AsyncSession],
        ingest: Callable[[UUID], Awaitable[None]],
    ) -> None:
        while True:
            ingestion_id = await self.pending.get()
            try:
                await ingest(ingestion_id)
            except Exception:  # noqa: BLE001 - a single job must not stop the consumer
                logger.error("Ingestion worker failed for attempt %s", ingestion_id)
                try:
                    async with sessions.begin() as session:
                        await session.execute(
                            update(IngestionAttempt)
                            .where(
                                IngestionAttempt.id == ingestion_id,
                                IngestionAttempt.state.in_(ACTIVE_STATES),
                            )
                            .values(
                                state="failed",
                                failure_reason="Could not finish repository ingestion",
                            )
                        )
                except SQLAlchemyError:
                    logger.error(
                        "Could not persist ingestion failure for %s", ingestion_id
                    )
            finally:
                self.pending.task_done()


def snapshot_work_root(settings: Settings) -> Path:
    database = (
        f"{settings.postgres_host}:{settings.postgres_port}/{settings.postgres_db}"
    )
    namespace = sha256(database.encode()).hexdigest()[:20]
    owner = f"-{os.getuid()}" if os.name == "posix" else ""
    return Path(tempfile.gettempdir()) / f"argus-snapshots{owner}-{namespace}"


def recover_work_root(root: Path) -> None:
    root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or (
        os.name == "posix"
        and (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700)
    ):
        raise OSError("Snapshot workspace must be a private directory")
    for child in root.iterdir():
        if fullmatch(r"attempt-[0-9a-f-]{36}-[a-z0-9_]+", child.name) and (
            stat.S_ISDIR(child.lstat().st_mode)
        ):
            shutil.rmtree(child)
