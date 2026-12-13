import asyncio
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from sqlalchemy import insert, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.git import Git, SnapshotError
from app.integrations.github import GitHubNotFound, GitHubUnavailable
from app.modules.indexing import processor
from app.modules.indexing.models import IngestionAttempt, SnapshotFile
from app.modules.indexing.queue import INTERRUPTED_REASON, completed_attempt
from app.modules.indexing.scan import (
    FILE_POLICY_VERSION,
    Manifest,
    ManifestFile,
    scan_snapshot,
)
from app.modules.repositories.service import RepositoryService

MAX_REPOSITORY_KIB = 256 * 1024
SCAN_TIMEOUT = 300


@dataclass(frozen=True)
class SnapshotTarget:
    branch_id: UUID
    sha: str
    policy_version: int
    processing_version: int | None

    def check_versions(self) -> None:
        if self.policy_version != FILE_POLICY_VERSION:
            raise SnapshotError("File selection policy changed")
        if self.processing_version != processor.PROCESSING_VERSION:
            raise SnapshotError("Source processing version changed")


async def reusable_manifest(
    repositories: RepositoryService, session: AsyncSession, target: SnapshotTarget
) -> IngestionAttempt | None:
    if (
        target.policy_version != FILE_POLICY_VERSION
        or target.processing_version != processor.PROCESSING_VERSION
        or not await repositories.snapshot_is_available(
            session, target.branch_id, target.sha
        )
    ):
        return None
    return await completed_attempt(
        session,
        target.branch_id,
        target.sha,
        target.policy_version,
        processor.PROCESSING_VERSION,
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
                        IngestionAttempt.processing_version,
                    )
                )
            ).one_or_none()
        if row is None:
            return
        target = SnapshotTarget(*row)
        try:
            await self._scan(ingestion_id, target)
        except asyncio.CancelledError:
            await self._finish(ingestion_id, "interrupted", INTERRUPTED_REASON)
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
        target.check_versions()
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
            manifest, chunk_count, fallback_file_count = await self._process_snapshot(
                directory, target
            )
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
                if target != SnapshotTarget(
                    attempt.branch_id,
                    attempt.target_sha,
                    attempt.policy_version,
                    attempt.processing_version,
                ):
                    raise SnapshotError("Ingestion target changed")
                target.check_versions()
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
                attempt.chunk_count = chunk_count
                attempt.fallback_file_count = fallback_file_count
        finally:
            await asyncio.to_thread(shutil.rmtree, workspace)

    async def _process_snapshot(
        self, directory: Path, target: SnapshotTarget
    ) -> tuple[Manifest, int, int]:
        chunk_count = fallback_file_count = 0
        try:
            async with (
                asyncio.timeout(SCAN_TIMEOUT),
                processor.source_processor(target.branch_id, target.sha) as child,
            ):

                async def visit(file: ManifestFile, blob: bytes) -> None:
                    nonlocal chunk_count, fallback_file_count
                    chunks, fallback = await processor.process_blob(
                        child, file.path, blob
                    )
                    chunk_count += chunks
                    fallback_file_count += fallback

                manifest = await scan_snapshot(
                    self.git, directory, target.sha, visit_source=visit
                )
        except TimeoutError:
            raise SnapshotError("Snapshot scan exceeded its time limit") from None
        return manifest, chunk_count, fallback_file_count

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
