import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import Insert, Result, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Executable

from app.integrations.github import RepositoryName
from app.main import app
from app.modules.indexing import processor
from app.modules.indexing import service as snapshots
from app.modules.indexing.models import IngestionAttempt, SnapshotFile
from app.modules.indexing.queue import MAX_PENDING
from app.modules.repositories.models import TrackedBranch
from tests.test_git_snapshots import LocalGit, git_command
from tests.test_repositories import metadata, repository_api, repository_id, token


class GatedGit(LocalGit):
    def __init__(self, source: Path) -> None:
        super().__init__(source)
        self.started: asyncio.Queue[Path] = asyncio.Queue()
        self.resume = asyncio.Semaphore(0)
        self.calls: list[str] = []

    async def acquire(
        self, repository: RepositoryName, branch: str, destination: Path
    ) -> None:
        self.calls.append(branch)
        await super().acquire(repository, branch, destination)
        self.started.put_nowait(destination.parent)
        await self.resume.acquire()


@pytest.fixture
def local_snapshot(tmp_path: Path) -> tuple[GatedGit, str]:
    source = tmp_path / "source"
    source.mkdir()
    git_command(source, "init", "-b", "main")
    (source / "app.py").write_text("print('Argus')\n")
    git_command(source, "add", "app.py")
    git_command(source, "commit", "-m", "First snapshot")
    return GatedGit(source), git_command(source, "rev-parse", "HEAD")


def progress_path(association_id: str, ingestion_id: str) -> str:
    return f"/repositories/{association_id}/ingestions/{ingestion_id}"


async def wait_until_ingested(
    client: httpx.AsyncClient, path: str, headers: dict[str, str]
) -> dict:
    async with asyncio.timeout(8):
        while True:
            response = await client.get(path, headers=headers)
            assert response.status_code == 200
            progress = response.json()
            if progress["state"] != "running":
                assert progress["state"] == "ingested"
                return progress
            await asyncio.sleep(0.02)


def test_queue_deduplicates_enforces_capacity_and_publishes_atomically(
    migrated_database: str,
    local_snapshot: tuple[GatedGit, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    git, sha = local_snapshot
    repo_id = repository_id()
    name = f"Owner/Queue-{repo_id}"
    url = f"https://github.com/{name}"
    branch_sha = sha
    monkeypatch.setattr(snapshots, "Git", lambda: git)

    def github(request: httpx.Request) -> httpx.Response:
        if "/branches/" in request.url.path:
            branch_name = request.url.path.rsplit("/", 1)[1]
            return httpx.Response(
                200, json={"name": branch_name, "commit": {"sha": branch_sha}}
            )
        assert request.url.path == f"/repos/{name}"
        return metadata(repo_id, name)

    async def check() -> None:
        nonlocal branch_sha
        manifest_written, publish = asyncio.Event(), asyncio.Event()
        execute = AsyncSession.execute

        async def pause_manifest_commit(
            session: AsyncSession, statement: Executable, *args: Any, **kwargs: Any
        ) -> Result[Any]:
            result = await execute(session, statement, *args, **kwargs)
            if (
                isinstance(statement, Insert)
                and statement.table.name == "snapshot_files"
            ):
                manifest_written.set()
                await publish.wait()
            return result

        monkeypatch.setattr(AsyncSession, "execute", pause_manifest_commit)
        async with repository_api(github) as client, asyncio.timeout(20):
            alice, bob, charlie = (
                await token(client),
                await token(client),
                await token(client),
            )

            async def add(auth: dict[str, str], branch: str = "main") -> httpx.Response:
                return await client.post(
                    "/repositories", headers=auth, json={"url": url, "branch": branch}
                )

            first, duplicate = await asyncio.gather(add(alice), add(bob))
            assert first.status_code == duplicate.status_code == 202
            first_id = first.json()["ingestion_id"]
            assert duplicate.json()["ingestion_id"] == first_id
            alice_id = first.json()["association_id"]
            bob_id = duplicate.json()["association_id"]
            assert alice_id != bob_id
            clone = await git.started.get()

            path = progress_path(alice_id, first_id)
            assert (await client.get(path)).status_code == 401
            assert (await client.get(path, headers=bob)).status_code == 404
            running = await client.get(path, headers=alice)
            assert running.json() == {
                "ingestion_id": first_id,
                "target_sha": sha,
                "state": "running",
                "stage": "acquiring",
                "tracked_count": None,
                "eligible_count": None,
                "failure_reason": None,
                "index_ready": False,
            }
            assert (
                await client.get(progress_path(alice_id, str(uuid4())), headers=alice)
            ).status_code == 404
            async with app.state.session_factory() as session:
                attempt = await session.get(IngestionAttempt, UUID(first_id))
                assert attempt is not None
                assert (attempt.chunk_count, attempt.fallback_file_count) == (
                    None,
                    None,
                )
                assert not await session.scalar(
                    select(func.count()).where(
                        SnapshotFile.ingestion_id == UUID(first_id)
                    )
                )

            branch_sha = "12" * 20
            assert (await add(charlie)).status_code == 409
            branch_sha = sha
            with monkeypatch.context() as changed:
                changed.setattr(
                    processor, "PROCESSING_VERSION", processor.PROCESSING_VERSION + 1
                )
                assert (await add(charlie)).status_code == 409
            queued = []
            for number in range(MAX_PENDING):
                response = await add(alice, f"branch-{number}")
                assert response.status_code == 202
                assert response.json()["state"] == "queued"
                queued.append(response.json())
            assert git.calls == ["main"]
            assert (
                await client.get(
                    progress_path(alice_id, queued[0]["ingestion_id"]), headers=alice
                )
            ).status_code == 404
            full = await add(charlie, "overflow")
            assert full.status_code == 503 and full.headers["Retry-After"]
            assert (await client.get("/repositories", headers=charlie)).json() == []
            async with app.state.session_factory() as session:
                assert (
                    await session.scalar(
                        select(func.count()).where(TrackedBranch.github_id == repo_id)
                    )
                    == MAX_PENDING + 1
                )
                assert (
                    await session.scalar(
                        select(func.count())
                        .select_from(IngestionAttempt)
                        .join(
                            TrackedBranch,
                            TrackedBranch.id == IngestionAttempt.branch_id,
                        )
                        .where(TrackedBranch.github_id == repo_id)
                    )
                    == MAX_PENDING + 1
                )

            joined = await add(charlie)
            assert (
                joined.status_code == 202 and joined.json()["ingestion_id"] == first_id
            )
            pending_dup = await add(bob, "branch-0")
            assert pending_dup.status_code == 202
            assert pending_dup.json()["ingestion_id"] == queued[0]["ingestion_id"]

            # The build continues after removing the original caller's association.
            removed = await client.delete(f"/repositories/{alice_id}", headers=alice)
            assert removed.status_code == 204
            assert (await client.get(path, headers=alice)).status_code == 404
            git.resume.release()
            await manifest_written.wait()
            bob_path = progress_path(bob_id, first_id)
            progress = (await client.get(bob_path, headers=bob)).json()
            assert (
                progress["state"] == "running" and progress["stage"] == "revalidating"
            )
            async with app.state.session_factory() as session:
                attempt = await session.get(IngestionAttempt, UUID(first_id))
                assert attempt is not None
                assert (attempt.chunk_count, attempt.fallback_file_count) == (
                    None,
                    None,
                )
                assert not await session.scalar(
                    select(func.count()).where(
                        SnapshotFile.ingestion_id == UUID(first_id)
                    )
                )
            publish.set()
            finished = await wait_until_ingested(client, bob_path, bob)
            assert finished["stage"] == "complete"
            assert finished["eligible_count"] == finished["tracked_count"] == 1
            async with app.state.session_factory() as session:
                attempt = await session.get(IngestionAttempt, UUID(first_id))
                assert attempt is not None
                assert (attempt.chunk_count, attempt.fallback_file_count) == (1, 0)
                files = (
                    await session.scalars(
                        select(SnapshotFile.path).where(
                            SnapshotFile.ingestion_id == UUID(first_id)
                        )
                    )
                ).all()
                assert files == ["app.py"]
            cached = await add(bob)
            assert cached.status_code == 200
            assert cached.json()["ingestion_id"] == first_id
            assert cached.json()["index_ready"] is False
            assert git.calls.count("main") == 1
            async with asyncio.timeout(2):
                while clone.exists():
                    await asyncio.sleep(0.01)

    asyncio.run(check())


def test_cancelled_admission_still_runs_and_restart_interrupts_unfinished_work(
    migrated_database: str,
    local_snapshot: tuple[GatedGit, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    git, sha = local_snapshot
    repo_id = repository_id()
    name = f"Owner/Restart-{repo_id}"
    url = f"https://github.com/{name}"
    work_root = tmp_path / "snapshots"
    monkeypatch.setattr("app.main.snapshot_work_root", lambda _settings: work_root)
    monkeypatch.setattr(snapshots, "Git", lambda: git)

    def github(request: httpx.Request) -> httpx.Response:
        if "/branches/" in request.url.path:
            branch_name = request.url.path.rsplit("/", 1)[1]
            return httpx.Response(
                200, json={"name": branch_name, "commit": {"sha": sha}}
            )
        return metadata(repo_id, name)

    async def check() -> None:
        committed, finish_commit = asyncio.Event(), asyncio.Event()
        commit: Callable[[AsyncSession], Awaitable[None]] = AsyncSession.commit

        async def pause_commit(session: AsyncSession) -> None:
            await commit(session)
            committed.set()
            await finish_commit.wait()

        async with asyncio.timeout(20):
            async with repository_api(github) as client:
                auth = await token(client)

                async def add(branch: str) -> httpx.Response:
                    return await client.post(
                        "/repositories",
                        headers=auth,
                        json={"url": url, "branch": branch},
                    )

                with monkeypatch.context() as patch:
                    patch.setattr(AsyncSession, "commit", pause_commit)
                    disconnected = asyncio.create_task(add("main"))
                    await asyncio.wait_for(committed.wait(), 5)
                    disconnected.cancel()
                    finish_commit.set()
                    with pytest.raises(asyncio.CancelledError):
                        await disconnected

                clone = await git.started.get()
                joined = await add("main")
                pending = await add("waiting")
                assert joined.status_code == pending.status_code == 202
                assert joined.json()["state"] == "running"
                assert pending.json()["state"] == "queued"

            assert not clone.exists()
            running_id = UUID(joined.json()["ingestion_id"])
            pending_id = UUID(pending.json()["ingestion_id"])
            # Restore the running state to simulate a process crash before shutdown cleanup.
            async with app.state.session_factory.begin() as session:
                interrupted = await session.get(IngestionAttempt, running_id)
                assert interrupted is not None and interrupted.state == "interrupted"
                await session.execute(
                    update(IngestionAttempt)
                    .where(IngestionAttempt.id == running_id)
                    .values(state="running", failure_reason=None)
                )
            orphan = work_root / f"attempt-{running_id}-12345678"
            orphan.mkdir()
            (orphan / "leftover").write_text("partial clone")
            unrelated = work_root / "unrelated"
            unrelated.mkdir()

            async with repository_api(github) as restarted:
                assert not orphan.exists() and unrelated.exists()
                for added, attempt_id in ((joined, running_id), (pending, pending_id)):
                    path = progress_path(
                        added.json()["association_id"], str(attempt_id)
                    )
                    response = await restarted.get(path, headers=auth)
                    assert response.json()["state"] == "interrupted"
                    assert (
                        response.json()["failure_reason"] == "Ingestion was interrupted"
                    )
                assert git.calls == ["main"]

                retried = await restarted.post(
                    "/repositories", headers=auth, json={"url": url}
                )
                assert retried.status_code == 202
                assert (
                    retried.json()["association_id"] == joined.json()["association_id"]
                )
                assert retried.json()["ingestion_id"] != str(running_id)
                await git.started.get()
                git.resume.release()
                path = progress_path(
                    retried.json()["association_id"], retried.json()["ingestion_id"]
                )
                await wait_until_ingested(restarted, path, auth)
                assert git.calls == ["main", "main"]

            async with repository_api(github) as restarted:
                complete = await restarted.get(path, headers=auth)
                assert complete.json()["state"] == "ingested"
                assert git.calls == ["main", "main"]

    asyncio.run(check())
