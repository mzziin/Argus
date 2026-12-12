import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import Select, delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.integrations.github import (
    GitHubClient,
    GitHubNotFound,
    GitHubUnavailable,
    PublicRepository,
    RepositoryName,
    parse_repository_url,
)
from app.modules.indexing.models import IngestionAttempt
from app.modules.indexing.queue import IngestionQueue
from app.modules.repositories.models import (
    Repository,
    RepositoryBinding,
    TrackedBranch,
    UserRepository,
)
from app.modules.repositories.schemas import (
    AddedRepository,
    IngestionProgress,
    RepositoryAssociation,
    RepositoryDiscovery,
)

PUBLIC_FRESHNESS = timedelta(minutes=15)


def utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class Observation:
    requested: RepositoryName
    remote: PublicRepository
    started_at: datetime
    recorded_at: datetime


@dataclass(frozen=True)
class BranchVerification:
    observation: Observation
    branch: str
    sha: str


class RepositoryService:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        github: GitHubClient,
        queue: IngestionQueue,
    ) -> None:
        self.sessions = sessions
        self.github = github
        self.queue = queue
        self.writes = asyncio.Lock()

    async def discover(self, name: RepositoryName, page: int) -> RepositoryDiscovery:
        observed = await self._observe(name, advisory=True)
        remote = observed.remote
        try:
            branches, next_page = await self.github.branches(remote, page)
        except GitHubNotFound:
            await self._suspend_repository(
                remote.name, observed.started_at, expected_id=remote.github_id
            )
            raise
        return RepositoryDiscovery(
            canonical_url=remote.name.url,
            default_branch=remote.default_branch,
            branches=branches,
            next_page=next_page,
        )

    async def add(
        self, user_id: UUID, name: RepositoryName, branch: str | None
    ) -> AddedRepository:
        try:
            observed = await self._observe(name)
            selected = branch if branch is not None else observed.remote.default_branch
            try:
                sha = await self.github.branch_sha(observed.remote, selected)
            except GitHubNotFound:
                await self._suspend_branch(observed, selected)
                raise
        except GitHubUnavailable:
            cached = await self._owned_fresh_association(user_id, name, branch)
            if cached is not None:
                return cached
            raise
        # Finish a submitted admission even if the request is cancelled during commit.
        admission = asyncio.create_task(self._grant(user_id, observed, selected, sha))
        try:
            return await asyncio.shield(admission)
        except asyncio.CancelledError:
            await asyncio.gather(admission, return_exceptions=True)
            raise

    async def list_associations(self, user_id: UUID) -> list[RepositoryAssociation]:
        async with self.sessions() as session:
            rows = await session.execute(
                _associations(user_id).order_by(
                    Repository.canonical_url, TrackedBranch.name, UserRepository.id
                )
            )
            now = utcnow()
            return [
                RepositoryAssociation(**_association_fields(*row, now)) for row in rows
            ]

    async def remove(self, user_id: UUID, association_id: UUID) -> bool:
        async with self.writes, self.sessions.begin() as session:
            removed = await session.scalar(
                delete(UserRepository)
                .where(
                    UserRepository.id == association_id,
                    UserRepository.user_id == user_id,
                )
                .returning(UserRepository.id)
            )
        return removed is not None

    async def ingestion_progress(
        self, user_id: UUID, association_id: UUID, ingestion_id: UUID
    ) -> IngestionProgress | None:
        async with self.sessions() as session:
            attempt = await session.scalar(
                select(IngestionAttempt)
                .join(
                    UserRepository,
                    UserRepository.branch_id == IngestionAttempt.branch_id,
                )
                .where(
                    UserRepository.id == association_id,
                    UserRepository.user_id == user_id,
                    IngestionAttempt.id == ingestion_id,
                )
            )
            return (
                IngestionProgress.from_attempt(attempt) if attempt is not None else None
            )

    async def verify_snapshot_branch(self, branch_id: UUID) -> BranchVerification:
        async with self.sessions() as session:
            row = (
                await session.execute(
                    select(
                        Repository.github_id,
                        Repository.canonical_url,
                        TrackedBranch.name,
                    )
                    .join(
                        TrackedBranch, TrackedBranch.github_id == Repository.github_id
                    )
                    .where(TrackedBranch.id == branch_id)
                )
            ).one_or_none()
        if row is None:
            raise GitHubNotFound
        github_id, url, branch = row
        observation = await self._observe(parse_repository_url(url), advisory=True)
        if observation.remote.github_id != github_id:
            raise GitHubNotFound
        try:
            sha = await self.github.branch_sha(observation.remote, branch)
        except GitHubNotFound:
            await self._suspend_branch(observation, branch)
            raise
        return BranchVerification(observation, branch, sha)

    async def accept_snapshot_verification(
        self, session: AsyncSession, branch_id: UUID, verification: BranchVerification
    ) -> None:
        """Recheck an observation in the caller's serialized write transaction."""
        observed = verification.observation
        repository = await _recheck_identity(session, observed)
        tracked = await session.get(TrackedBranch, branch_id)
        if tracked is None or (tracked.github_id, tracked.name) != (
            repository.github_id,
            verification.branch,
        ):
            raise GitHubNotFound
        _refresh_tracked(tracked, observed, verification.sha)
        if not _is_available(repository, tracked, utcnow()):
            raise GitHubUnavailable

    async def snapshot_is_available(
        self, session: AsyncSession, branch_id: UUID, sha: str
    ) -> bool:
        row = (
            await session.execute(
                select(Repository, TrackedBranch)
                .join(TrackedBranch, TrackedBranch.github_id == Repository.github_id)
                .where(TrackedBranch.id == branch_id, TrackedBranch.target_sha == sha)
            )
        ).one_or_none()
        return row is not None and _is_available(*row, utcnow())

    async def _observe(
        self, name: RepositoryName, *, advisory: bool = False
    ) -> Observation:
        started_at = utcnow()
        try:
            remote = await self.github.metadata(name)
        except GitHubNotFound:
            await self._suspend_repository(name, started_at)
            raise

        async with self.writes, self.sessions.begin() as session:
            recorded_at = utcnow()
            keys = {name.key, remote.name.key}
            bindings = (
                await session.scalars(
                    select(RepositoryBinding).where(RepositoryBinding.url_key.in_(keys))
                )
            ).all()
            repository = await session.get(Repository, remote.github_id)
            if any(_after(binding.changed_at, started_at) for binding in bindings) or (
                repository is not None
                and (
                    _after(repository.suspended_at, started_at)
                    or _after(repository.identity_changed_at, started_at)
                )
            ):
                raise GitHubUnavailable

            if advisory and repository is None and not bindings:
                return Observation(name, remote, started_at, recorded_at)

            if repository is None:
                session.add(
                    Repository(
                        github_id=remote.github_id,
                        canonical_url=remote.name.url,
                        default_branch=remote.default_branch,
                    )
                )
                await session.flush()
            elif (repository.canonical_url, repository.default_branch) != (
                remote.name.url,
                remote.default_branch,
            ):
                repository.canonical_url = remote.name.url
                repository.default_branch = remote.default_branch
                repository.identity_changed_at = recorded_at

            for binding in bindings:
                keys.remove(binding.url_key)
                if binding.github_id != remote.github_id:
                    previous = await session.get(Repository, binding.github_id)
                    if previous is not None:
                        previous.suspended_at = recorded_at
                    binding.github_id = remote.github_id
                    binding.changed_at = recorded_at
            session.add_all(
                RepositoryBinding(url_key=key, github_id=remote.github_id)
                for key in keys
            )
        return Observation(name, remote, started_at, recorded_at)

    async def _grant(
        self, user_id: UUID, observed: Observation, branch: str, sha: str
    ) -> AddedRepository:
        async with self.writes, self.sessions() as session:
            repository = await _recheck_identity(session, observed)
            tracked = await _tracked_branch(session, repository.github_id, branch)
            if tracked is None:
                tracked = TrackedBranch(
                    github_id=repository.github_id,
                    name=branch,
                    target_sha=sha,
                    verified_at=observed.started_at,
                )
                session.add(tracked)
                await session.flush()
            else:
                _refresh_tracked(tracked, observed, sha)

            now = utcnow()
            if not _is_available(repository, tracked, now):
                raise GitHubUnavailable
            attempt, enqueue = await self.queue.admit(session, tracked.id, sha)
            assert attempt is not None
            association = await session.scalar(
                select(UserRepository).where(
                    UserRepository.user_id == user_id,
                    UserRepository.branch_id == tracked.id,
                )
            )
            if association is None:
                association = UserRepository(user_id=user_id, branch_id=tracked.id)
                session.add(association)
                await session.flush()
            result = AddedRepository(
                **_association_fields(association, repository, tracked, now),
                ingestion_id=attempt.id,
                target_sha=attempt.target_sha,
                state=attempt.state,
            )
            await session.commit()
            if enqueue:
                self.queue.enqueue(result.ingestion_id)
        return result

    async def _owned_fresh_association(
        self, user_id: UUID, name: RepositoryName, branch: str | None
    ) -> AddedRepository | None:
        async with self.writes, self.sessions() as session:
            row = (
                await session.execute(
                    _associations(user_id)
                    .join(
                        RepositoryBinding,
                        RepositoryBinding.github_id == Repository.github_id,
                    )
                    .where(
                        RepositoryBinding.url_key == name.key,
                        TrackedBranch.name
                        == (Repository.default_branch if branch is None else branch),
                    )
                )
            ).one_or_none()
            now = utcnow()
            if row is not None:
                association, repository, tracked = row
                if _is_available(repository, tracked, now):
                    attempt, _ = await self.queue.admit(
                        session, tracked.id, tracked.target_sha, allow_new=False
                    )
                    if attempt is not None:
                        return AddedRepository(
                            **_association_fields(
                                association, repository, tracked, now
                            ),
                            ingestion_id=attempt.id,
                            target_sha=attempt.target_sha,
                            state=attempt.state,
                        )
        return None

    async def _suspend_repository(
        self,
        name: RepositoryName,
        started_at: datetime,
        *,
        expected_id: int | None = None,
    ) -> None:
        async with self.writes, self.sessions.begin() as session:
            binding = await session.get(RepositoryBinding, name.key)
            if (
                binding is not None
                and not _after(binding.changed_at, started_at)
                and (expected_id is None or binding.github_id == expected_id)
            ):
                repository = await session.get(Repository, binding.github_id)
                if repository is not None:
                    binding.changed_at = repository.suspended_at = utcnow()

    async def _suspend_branch(self, observed: Observation, branch: str) -> None:
        async with self.writes, self.sessions.begin() as session:
            repository = await _recheck_identity(session, observed)
            tracked = await _tracked_branch(session, repository.github_id, branch)
            if tracked is not None:
                tracked.suspended_at = utcnow()


def _associations(
    user_id: UUID,
) -> Select[tuple[UserRepository, Repository, TrackedBranch]]:
    return (
        select(UserRepository, Repository, TrackedBranch)
        .join(TrackedBranch, TrackedBranch.id == UserRepository.branch_id)
        .join(Repository, Repository.github_id == TrackedBranch.github_id)
        .where(UserRepository.user_id == user_id)
    )


def _association_fields(
    association: UserRepository,
    repository: Repository,
    branch: TrackedBranch,
    now: datetime,
) -> dict[str, UUID | str | bool]:
    return {
        "association_id": association.id,
        "canonical_url": repository.canonical_url,
        "branch": branch.name,
        "available": _is_available(repository, branch, now),
    }


def _after(timestamp: datetime | None, threshold: datetime) -> bool:
    return timestamp is not None and timestamp > threshold


def _refresh_tracked(tracked: TrackedBranch, observed: Observation, sha: str) -> None:
    if _after(tracked.suspended_at, observed.started_at):
        raise GitHubUnavailable
    if tracked.verified_at <= observed.started_at:
        tracked.target_sha = sha
        tracked.verified_at = observed.started_at
    elif tracked.target_sha != sha:
        raise GitHubUnavailable


def _is_available(repository: Repository, branch: TrackedBranch, now: datetime) -> bool:
    return (
        now < branch.verified_at + PUBLIC_FRESHNESS
        and (
            repository.suspended_at is None
            or repository.suspended_at < branch.verified_at
        )
        and (branch.suspended_at is None or branch.suspended_at < branch.verified_at)
    )


async def _tracked_branch(
    session: AsyncSession, github_id: int, branch: str
) -> TrackedBranch | None:
    return await session.scalar(
        select(TrackedBranch).where(
            TrackedBranch.github_id == github_id, TrackedBranch.name == branch
        )
    )


async def _recheck_identity(session: AsyncSession, observed: Observation) -> Repository:
    remote = observed.remote
    repository = await session.get(Repository, remote.github_id)
    binding = await session.get(RepositoryBinding, observed.requested.key)
    if (
        repository is None
        or binding is None
        or binding.github_id != remote.github_id
        or _after(binding.changed_at, observed.recorded_at)
        or _after(repository.suspended_at, observed.recorded_at)
        or _after(repository.identity_changed_at, observed.recorded_at)
    ):
        raise GitHubUnavailable
    return repository
