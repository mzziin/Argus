import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from sqlalchemy import select, text, update

from app.core.config import Settings
from app.core.database import lifespan as database_lifespan
from app.integrations.git import SnapshotError
from app.main import app
from app.modules.indexing import processor, service
from app.modules.indexing.models import IngestionAttempt, SnapshotFile
from tests.test_git_snapshots import LocalGit, git_command
from tests.test_repositories import metadata, repository_api, repository_id, token
from tests.test_source_parsing import SAMPLES


def configure_repository(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    files: dict[str, bytes],
) -> tuple[str, Path, Callable[[httpx.Request], httpx.Response]]:
    source = tmp_path / "source"
    source.mkdir()
    git_command(source, "init", "-b", "main")
    for filename, content in files.items():
        path = source / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    git_command(source, "add", ".")
    git_command(source, "commit", "-m", "Test snapshot")
    sha = git_command(source, "rev-parse", "HEAD")
    repo_id = repository_id()
    name = f"Owner/Processing-{repo_id}"
    work_root = tmp_path / "snapshots"
    monkeypatch.setattr("app.main.snapshot_work_root", lambda _settings: work_root)
    monkeypatch.setattr(service, "Git", lambda: LocalGit(source))

    def github(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/branches/main"):
            return httpx.Response(200, json={"name": "main", "commit": {"sha": sha}})
        assert request.url.path == f"/repos/{name}"
        return metadata(repo_id, name)

    return f"https://github.com/{name}", work_root, github


async def wait_for_terminal(attempt_id: UUID) -> IngestionAttempt:
    async with asyncio.timeout(12):
        while True:
            async with app.state.session_factory() as session:
                attempt = await session.get(IngestionAttempt, attempt_id)
                assert attempt is not None
                if attempt.state not in {"queued", "running"}:
                    return attempt
            await asyncio.sleep(0.02)


async def manifest_paths(attempt_id: UUID) -> set[str]:
    async with app.state.session_factory() as session:
        return set(
            await session.scalars(
                select(SnapshotFile.path).where(SnapshotFile.ingestion_id == attempt_id)
            )
        )


async def wait_for_cleanup(work_root: Path) -> None:
    async with asyncio.timeout(3):
        while list(work_root.iterdir()):
            await asyncio.sleep(0.02)


def test_mixed_snapshot_reprocesses_legacy_and_changed_versions(
    migrated_database: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    eligible = {
        "source" + suffixes.split()[0]: content
        for suffixes, _language, content in SAMPLES
    }
    eligible |= {"broken.py": b"def good(): pass\nvalue =\n", "empty.py": b""}
    excluded = {
        "binary.py": b"x\0y",
        "invalid.py": b"\xff",
        "generated.py": b"# Code generated. Do not edit.\n",
        "vendor/example.py": b"def sample(): pass\n",
        "unsupported.md": b"# Nothing to parse",
    }
    url, work_root, github = configure_repository(
        tmp_path, monkeypatch, eligible | excluded
    )
    seen: list[str] = []
    process_blob = processor.process_blob

    async def inspect(
        process: asyncio.subprocess.Process, path: str, blob: bytes
    ) -> tuple[int, int]:
        assert blob == eligible[path]
        seen.append(path)
        return await process_blob(process, path, blob)

    monkeypatch.setattr(processor, "process_blob", inspect)

    async def check() -> None:
        async with repository_api(github) as client:
            auth = await token(client)

            async def add(status: int) -> UUID:
                response = await client.post(
                    "/repositories", json={"url": url}, headers=auth
                )
                assert response.status_code == status
                assert response.json()["index_ready"] is False
                return UUID(response.json()["ingestion_id"])

            async def check_result(attempt_id: UUID) -> None:
                attempt = await wait_for_terminal(attempt_id)
                assert attempt.state == "ingested", attempt.failure_reason
                assert attempt.processing_version == processor.PROCESSING_VERSION
                assert attempt.eligible_count == len(eligible)
                assert attempt.tracked_count == len(eligible) + len(excluded)
                assert attempt.fallback_file_count == 1
                assert attempt.chunk_count == 11
                assert await manifest_paths(attempt_id) == eligible.keys()
                await wait_for_cleanup(work_root)

            first = await add(202)
            await check_result(first)
            assert await add(200) == first

            async with app.state.session_factory.begin() as session:
                await session.execute(
                    update(IngestionAttempt)
                    .where(IngestionAttempt.id == first)
                    .values(
                        processing_version=None,
                        chunk_count=None,
                        fallback_file_count=None,
                    )
                )
            legacy_replacement = await add(202)
            assert legacy_replacement != first
            await check_result(legacy_replacement)

            monkeypatch.setattr(
                processor, "PROCESSING_VERSION", processor.PROCESSING_VERSION + 1
            )
            current = await add(202)
            assert current not in {first, legacy_replacement}
            await check_result(current)
            assert await add(200) == current
            assert await manifest_paths(first) == eligible.keys()
            assert await manifest_paths(legacy_replacement) == eligible.keys()
            assert seen == sorted(eligible) * 3
            assert set(SnapshotFile.__table__.columns.keys()) == {
                "ingestion_id",
                "entry_number",
                "path",
                "blob_id",
                "size",
            }

    asyncio.run(check())


@pytest.mark.parametrize("files", [{"binary.py": b"\0"}, {"empty.py": b" \r\n"}])
def test_zero_chunks_publish_success(
    migrated_database: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    files: dict[str, bytes],
) -> None:
    url, work_root, github = configure_repository(tmp_path, monkeypatch, files)

    async def check() -> None:
        async with repository_api(github) as client:
            response = await client.post(
                "/repositories", json={"url": url}, headers=await token(client)
            )
            assert response.status_code == 202
            attempt = await wait_for_terminal(UUID(response.json()["ingestion_id"]))
            assert (
                attempt.state,
                attempt.chunk_count,
                attempt.fallback_file_count,
            ) == ("ingested", 0, 0)
            assert attempt.eligible_count == int("empty.py" in files)
            await wait_for_cleanup(work_root)

    asyncio.run(check())


@pytest.mark.parametrize(
    ("mode", "reason"),
    [
        ("parse", "Could not parse source file"),
        ("chunk", "Could not tokenize source file"),
        ("timeout", "Snapshot scan exceeded its time limit"),
        ("cancel", "Ingestion was interrupted"),
        ("version", "Source processing version changed"),
    ],
)
def test_processing_failure_cleans_worker_and_snapshot(
    migrated_database: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    reason: str,
) -> None:
    url, work_root, github = configure_repository(
        tmp_path, monkeypatch, {"app.py": b"x = 1\n"}
    )
    # A controlled subprocess consumes the real protocol and deliberately stalls or responds.
    worker = tmp_path / "worker"
    module = worker / "app" / "modules" / "indexing" / "processor.py"
    module.parent.mkdir(parents=True)
    marker = worker / "started"
    reply = mode if mode in {"parse", "chunk"} else [1, 0]
    delay = 60 if mode in {"timeout", "cancel"} else 0
    module.write_text(
        "import json, pathlib, sys, time\n"
        "for header in sys.stdin.buffer:\n"
        "    path, size = json.loads(header)\n"
        "    sys.stdin.buffer.read(size)\n"
        f"    pathlib.Path({str(marker)!r}).touch()\n"
        f"    time.sleep({delay})\n"
        f"    print(json.dumps({reply!r}), flush=True)\n"
    )
    monkeypatch.setattr(processor, "_BACKEND", worker)
    if mode == "timeout":
        monkeypatch.setattr(service, "SCAN_TIMEOUT", 2)
    process_started = processor.source_processor
    children: list[asyncio.subprocess.Process] = []

    @asynccontextmanager
    async def observe(
        branch_id: UUID, sha: str
    ) -> AsyncIterator[asyncio.subprocess.Process]:
        async with process_started(branch_id, sha) as child:
            children.append(child)
            yield child

    monkeypatch.setattr(processor, "source_processor", observe)
    if mode == "version":
        process_blob = processor.process_blob

        async def change_version(
            child: asyncio.subprocess.Process, path: str, blob: bytes
        ) -> tuple[int, int]:
            result = await process_blob(child, path, blob)
            monkeypatch.setattr(
                processor, "PROCESSING_VERSION", processor.PROCESSING_VERSION + 1
            )
            return result

        monkeypatch.setattr(processor, "process_blob", change_version)

    async def check() -> None:
        async with repository_api(github) as client:
            auth = await token(client)
            response = await client.post(
                "/repositories", json={"url": url}, headers=auth
            )
            assert response.status_code == 202
            result = response.json()
            attempt_id = UUID(result["ingestion_id"])
            if mode in {"timeout", "cancel"}:
                async with asyncio.timeout(5):
                    while not marker.exists():
                        await asyncio.sleep(0.01)
                progress_path = (
                    f"/repositories/{result['association_id']}/ingestions/{attempt_id}"
                )
                async with asyncio.timeout(1):
                    progress = await client.get(progress_path, headers=auth)
                assert progress.status_code == 200
                assert progress.json()["stage"] == "scanning"
                assert progress.json()["state"] == "running"
                async with app.state.session_factory() as session:
                    assert not await session.scalar(
                        text(
                            "SELECT count(*) FROM pg_stat_activity "
                            "WHERE datname = current_database() AND pid != pg_backend_pid() "
                            "AND state = 'idle in transaction'"
                        )
                    )
            if mode != "cancel":
                await wait_for_terminal(attempt_id)
        async with database_lifespan(app, Settings()):
            attempt = await wait_for_terminal(attempt_id)
            assert attempt.state == ("interrupted" if mode == "cancel" else "failed")
            assert attempt.failure_reason == reason
            assert (attempt.chunk_count, attempt.fallback_file_count) == (None, None)
            assert await manifest_paths(attempt_id) == set()
        assert marker.exists()
        assert len(children) == 1 and children[0].returncode is not None
        assert not list(work_root.iterdir())

    asyncio.run(check())


@pytest.mark.parametrize(
    ("function", "code"), [("parse_source", "parse"), ("chunk_source", "chunk")]
)
def test_processor_never_returns_unexpected_exception_details(
    monkeypatch: pytest.MonkeyPatch, function: str, code: str
) -> None:
    def fail(*_arguments: object) -> None:
        raise SnapshotError("source text must remain local")

    monkeypatch.setattr(processor, function, fail)
    assert (
        processor._process_file(UUID(int=0), "0" * 40, "example.py", b"x = 1\n") == code
    )
