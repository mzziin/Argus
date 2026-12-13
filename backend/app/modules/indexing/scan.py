import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from app.integrations import git as git_integration
from app.integrations.git import Git, SnapshotError
from app.modules.indexing.languages import detect_language

FILE_POLICY_VERSION = 1
MAX_TRACKED_ENTRIES = 10_000
MAX_FILE_BYTES = 1024 * 1024
EXCLUDED_DIRECTORIES = frozenset(
    {
        ".git",
        ".venv",
        "node_modules",
        "vendor",
        "vendors",
        "third_party",
        "third-party",
        "build",
        "dist",
        "target",
        "generated",
        "__pycache__",
        "secrets",
        "credentials",
        "private_keys",
    }
)
GENERATED_SUFFIXES = (
    ".min.js",
    ".g.cs",
    ".designer.cs",
    ".generated.cs",
    ".generated.js",
    ".generated.ts",
    ".pb.go",
)
SENSITIVE_STEMS = frozenset(
    {"secret", "secrets", "credentials", "private_key", "id_rsa", "id_ed25519"}
)


@dataclass(frozen=True)
class ManifestFile:
    path: str
    blob_id: str
    size: int


@dataclass(frozen=True)
class Manifest:
    tracked_count: int
    files: list[ManifestFile]


async def scan_snapshot(
    git: Git,
    directory: Path,
    sha: str,
    *,
    visit_source: Callable[[ManifestFile, bytes], Awaitable[None]] | None = None,
) -> Manifest:
    candidates = []
    tracked_count = 0
    async with git.process(directory, "ls-tree", "-r", "-l", "-z", sha) as process:
        assert process.stdout is not None
        while record := await _read_record(process.stdout):
            tracked_count += 1
            if tracked_count > MAX_TRACKED_ENTRIES:
                raise SnapshotError("Snapshot exceeded the tracked entry limit")
            if candidate := _candidate(record):
                candidates.append(candidate)

    files = []
    if candidates:
        async with git.process(
            directory, "cat-file", "--batch", stdin=True, whole_process_timeout=False
        ) as process:
            for candidate in candidates:
                try:
                    async with asyncio.timeout(git_integration.GIT_TIMEOUT):
                        blob = await _eligible_blob(process, candidate)
                except TimeoutError:
                    raise SnapshotError("Git exceeded its time limit") from None
                if blob is not None:
                    if visit_source is not None:
                        await visit_source(candidate, blob)
                    files.append(candidate)
                del blob
    return Manifest(tracked_count, files)


async def _read_record(reader: asyncio.StreamReader) -> bytes:
    try:
        return (await reader.readuntil(b"\0"))[:-1]
    except asyncio.IncompleteReadError as error:
        if not error.partial:
            return b""
        raise SnapshotError("Git returned an invalid tree entry") from None
    except asyncio.LimitOverrunError:
        raise SnapshotError("Git returned an invalid tree entry") from None


def _candidate(record: bytes) -> ManifestFile | None:
    try:
        header, raw_path = record.split(b"\t", 1)
        mode, kind, digest, size_field = header.split()
        if mode not in (b"100644", b"100755") or kind != b"blob":
            return None
        size = int(size_field)
        if not 0 <= size <= MAX_FILE_BYTES:
            return None
        if not re.fullmatch(rb"[0-9a-f]{40}", digest):
            raise ValueError
        path = raw_path.decode("utf-8")
    except UnicodeDecodeError:
        return None
    except ValueError:
        raise SnapshotError("Git returned an invalid tree entry") from None

    parts = path.casefold().split("/")
    if (
        "\\" in path
        or any(ord(char) < 32 or ord(char) == 127 for char in path)
        or any(part in {"", ".", ".."} for part in parts)
        or EXCLUDED_DIRECTORIES.intersection(parts[:-1])
    ):
        return None
    filename = PurePosixPath(parts[-1])
    if (
        detect_language(filename.name) is None
        or filename.name.endswith(GENERATED_SUFFIXES)
        or filename.stem in SENSITIVE_STEMS
        or filename.name.startswith(".env.")
    ):
        return None
    return ManifestFile(path, digest.decode("ascii"), size)


async def _eligible_blob(
    process: asyncio.subprocess.Process, candidate: ManifestFile
) -> bytes | None:
    assert process.stdin is not None and process.stdout is not None
    process.stdin.write(candidate.blob_id.encode("ascii") + b"\n")
    await process.stdin.drain()
    header = (await process.stdout.readline()).split()
    if header != [
        candidate.blob_id.encode("ascii"),
        b"blob",
        str(candidate.size).encode("ascii"),
    ]:
        raise SnapshotError("Git returned an invalid source blob")
    try:
        blob = await process.stdout.readexactly(candidate.size)
        if await process.stdout.readexactly(1) != b"\n":
            raise SnapshotError("Git returned an invalid source blob")
    except asyncio.IncompleteReadError:
        raise SnapshotError("Git returned an incomplete source blob") from None
    if b"\0" in blob:
        return None
    try:
        blob.decode("utf-8")
    except UnicodeDecodeError:
        return None
    header = blob[:4096].lower()
    if b"do not edit" in header and (
        b"code generated" in header or b"auto-generated" in header
    ):
        return None
    return blob
