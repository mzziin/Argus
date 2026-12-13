import asyncio
import os
import signal
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from app.integrations.github import RepositoryName, validate_branch

GIT_TIMEOUT = 120
DISK_LIMIT = 512 * 1024 * 1024
DIAGNOSTIC_LIMIT = 64 * 1024
DISK_SAMPLE_INTERVAL = 0.25


class SnapshotError(Exception):
    """A safe reason that can be displayed to the owner of an ingestion."""


class Git:
    async def acquire(
        self, repository: RepositoryName, branch: str, destination: Path
    ) -> None:
        branch = validate_branch(branch)
        diagnostics = bytearray()
        async with self.process(
            destination.parent,
            "clone",
            "--depth",
            "1",
            "--single-branch",
            "--no-tags",
            "--no-checkout",
            "--no-recurse-submodules",
            "--no-local",
            "--template=",
            "--branch",
            branch,
            "--",
            self._remote_url(repository),
            str(destination),
            diagnostics=diagnostics,
        ) as process:
            assert process.stdout is not None
            stdout = asyncio.create_task(_drain(process.stdout, diagnostics))
            try:
                while not stdout.done() or process.returncode is None:
                    await self.check_disk(destination)
                    await asyncio.sleep(DISK_SAMPLE_INTERVAL)
                await stdout
            finally:
                if not stdout.done():
                    stdout.cancel()
                    with suppress(asyncio.CancelledError):
                        await stdout
        await self.check_disk(destination)

    async def check_disk(self, destination: Path) -> None:
        if await asyncio.to_thread(_disk_size, destination) > DISK_LIMIT:
            raise SnapshotError("Clone exceeded the disk limit")

    async def head(self, directory: Path) -> str:
        async with self.process(
            directory, "rev-parse", "--verify", "HEAD^{commit}"
        ) as process:
            assert process.stdout is not None
            value = await process.stdout.readline()
            return value.strip().decode("ascii", errors="replace")

    @asynccontextmanager
    async def process(
        self,
        directory: Path,
        *arguments: str,
        stdin: bool = False,
        diagnostics: bytearray | None = None,
        whole_process_timeout: bool = True,
    ) -> AsyncIterator[asyncio.subprocess.Process]:
        if os.name != "posix":
            raise SnapshotError("Snapshot acquisition requires POSIX process groups")
        try:
            async with asyncio.timeout(GIT_TIMEOUT if whole_process_timeout else None):
                process = await asyncio.create_subprocess_exec(
                    "git",
                    "-c",
                    f"core.hooksPath={os.devnull}",
                    "-c",
                    "credential.helper=",
                    "-c",
                    "http.followRedirects=false",
                    "-c",
                    "gc.auto=0",
                    *arguments,
                    cwd=directory,
                    env=self._environment(directory),
                    start_new_session=True,
                    stdin=asyncio.subprocess.PIPE
                    if stdin
                    else asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                assert process.stderr is not None and process.stdout is not None
                stderr = asyncio.create_task(_drain(process.stderr, diagnostics))
                try:
                    yield process
                    async with asyncio.timeout(GIT_TIMEOUT):
                        if process.stdin is not None:
                            process.stdin.close()
                        await _drain(process.stdout, diagnostics)
                        await asyncio.shield(stderr)
                        if await process.wait() != 0:
                            raise SnapshotError(
                                "Git could not read the repository snapshot"
                            )
                except BaseException:
                    # The group can still have children when the Git leader has exited.
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                    if process.stdin is not None:
                        process.stdin.close()
                    await asyncio.gather(_drain(process.stdout), stderr, process.wait())
                    raise
        except TimeoutError:
            raise SnapshotError("Git exceeded its time limit") from None
        except OSError:
            raise SnapshotError("Git could not read the repository snapshot") from None

    def _remote_url(self, repository: RepositoryName) -> str:
        return f"{repository.url}.git"

    def _environment(self, directory: Path) -> dict[str, str]:
        path = os.pathsep.join(
            part for part in os.get_exec_path() if os.path.isabs(part)
        )
        return {
            "PATH": path or os.defpath,
            "HOME": str(directory),
            "XDG_CONFIG_HOME": str(directory),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ALLOW_PROTOCOL": "https",
            "GIT_LFS_SKIP_SMUDGE": "1",
        }


async def _drain(
    reader: asyncio.StreamReader, diagnostics: bytearray | None = None
) -> None:
    while chunk := await reader.read(16384):
        if diagnostics is not None and len(diagnostics) < DIAGNOSTIC_LIMIT:
            diagnostics.extend(chunk[: DIAGNOSTIC_LIMIT - len(diagnostics)])


def _disk_size(directory: Path) -> int:
    total = 0
    for root, directories, files in os.walk(directory):
        for name in directories + files:
            try:
                entry = (Path(root) / name).lstat()
            except FileNotFoundError:
                continue
            total += max(entry.st_size, entry.st_blocks * 512)
            if total > DISK_LIMIT:
                return total
    return total
