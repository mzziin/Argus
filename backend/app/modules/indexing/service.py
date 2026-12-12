import asyncio
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from sqlalchemy import insert, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.git import Git, SnapshotError
from app.integrations.github import GitHubNotFound, GitHubUnavailable
from app.modules.indexing.models import IngestionAttempt, SnapshotFile
from app.modules.indexing.scan import FILE_POLICY_VERSION, scan_snapshot
from app.modules.repositories.service import RepositoryService

MAX_REPOSITORY_KIB = 256 * 1024


@dataclass(frozen=True)
class SnapshotTarget:
    branch_id: UUID
    sha: str
    policy_version: int


async def reusable_manifest(
    repositories: RepositoryService, session: AsyncSession, target: SnapshotTarget
) -> IngestionAttempt | None:
    if (
        target.policy_version != FILE_POLICY_VERSION
        or not await repositories.snapshot_is_available(
            session, target.branch_id, target.sha
        )
    ):
        return None
    return await session.scalar(
        select(IngestionAttempt)
        .where(
            IngestionAttempt.branch_id == target.branch_id,
            IngestionAttempt.target_sha == target.sha,
            IngestionAttempt.policy_version == target.policy_version,
            IngestionAttempt.state == "ingested",
        )
        .order_by(IngestionAttempt.id)
        .limit(1)
    )


class SnapshotIngestor:
    def __init__(
        self, repositories: RepositoryService, work_root: Path, git: Git | None = None
    ) -> None:
        self.repositories = repositories
        self.work_root = work_root
        self.git = git if git is not None else Git()

    async def run(self, ingestion_id: UUID) -> None:
        async with self.repositories.sessions.begin() as session:
            row = (
                await session.execute(
                    update(IngestionAttempt)
                    .where(
                        IngestionAttempt.id == ingestion_id,
                        IngestionAttempt.state == "queued",
                    )
                    .values(state="running", stage="verifying")
                    .returning(
                        IngestionAttempt.branch_id,
                        IngestionAttempt.target_sha,
                        IngestionAttempt.policy_version,
                    )
                )
            ).one_or_none()
        if row is None:
            return
        target = SnapshotTarget(*row)
        try:
            await self._scan(ingestion_id, target)
        except asyncio.CancelledError:
            await self._finish(ingestion_id, "interrupted", "Ingestion was interrupted")
            raise
        except GitHubNotFound:
            await self._finish(
                ingestion_id, "failed", "Public repository or branch is unavailable"
            )
        except GitHubUnavailable:
            await self._finish(
                ingestion_id, "failed", "GitHub verification unavailable. Retry later."
            )
        except SnapshotError as error:
            await self._finish(ingestion_id, "failed", str(error))
        except OSError:
            await self._finish(
                ingestion_id, "failed", "Could not use temporary snapshot storage"
            )
        except SQLAlchemyError:
            await self._finish(
                ingestion_id, "failed", "Could not save snapshot progress"
            )

    async def _scan(self, ingestion_id: UUID, target: SnapshotTarget) -> None:
        if target.policy_version != FILE_POLICY_VERSION:
            raise SnapshotError("File selection policy changed")
        verified = await self.repositories.verify_snapshot_branch(target.branch_id)
        async with (
            self.repositories.writes,
            self.repositories.sessions.begin() as session,
        ):
            await self.repositories.accept_snapshot_verification(
                session, target.branch_id, verified
            )
        if verified.sha != target.sha:
            raise SnapshotError("Branch moved before the target commit was acquired")
        remote = verified.observation.remote
        if remote.size_kib is not None and remote.size_kib > MAX_REPOSITORY_KIB:
            raise SnapshotError("Repository exceeds the acquisition size limit")

        workspace = Path(
            tempfile.mkdtemp(dir=self.work_root, prefix=f"attempt-{ingestion_id}-")
        )
        directory = workspace / "repository"
        try:
            await self._stage(ingestion_id, "acquiring")
            await self.git.acquire(remote.name, verified.branch, directory)
            if await self.git.head(directory) != target.sha:
                raise SnapshotError(
                    "Branch moved before the target commit was acquired"
                )
            await self.git.check_disk(directory)

            await self._stage(ingestion_id, "scanning")
            manifest = await scan_snapshot(self.git, directory, target.sha)
            await self._stage(
                ingestion_id,
                "revalidating",
                manifest.tracked_count,
                len(manifest.files),
            )
            final = await self.repositories.verify_snapshot_branch(target.branch_id)
            async with (
                self.repositories.writes,
                self.repositories.sessions.begin() as session,
            ):
                await self.repositories.accept_snapshot_verification(
                    session, target.branch_id, final
                )
                attempt = await session.get(
                    IngestionAttempt, ingestion_id, with_for_update=True
                )
                if attempt is None or attempt.state != "running":
                    return
                if manifest.files:
                    await session.execute(
                        insert(SnapshotFile),
                        [
                            {
                                "ingestion_id": ingestion_id,
                                "entry_number": number,
                                "path": file.path,
                                "blob_id": file.blob_id,
                                "size": file.size,
                            }
                            for number, file in enumerate(manifest.files)
                        ],
                    )
                attempt.state = "ingested"
                attempt.stage = "complete"
                attempt.tracked_count = manifest.tracked_count
                attempt.eligible_count = len(manifest.files)
        finally:
            await asyncio.to_thread(shutil.rmtree, workspace)

    async def _stage(
        self,
        ingestion_id: UUID,
        stage: str,
        tracked_count: int | None = None,
        eligible_count: int | None = None,
    ) -> None:
        async with self.repositories.sessions.begin() as session:
            await session.execute(
                update(IngestionAttempt)
                .where(
                    IngestionAttempt.id == ingestion_id,
                    IngestionAttempt.state == "running",
                )
                .values(
                    stage=stage,
                    tracked_count=tracked_count,
                    eligible_count=eligible_count,
                )
            )

    async def _finish(self, ingestion_id: UUID, state: str, reason: str) -> None:
        async with self.repositories.sessions.begin() as session:
            await session.execute(
                update(IngestionAttempt)
                .where(
                    IngestionAttempt.id == ingestion_id,
                    IngestionAttempt.state == "running",
                )
                .values(state=state, failure_reason=reason)
            )
