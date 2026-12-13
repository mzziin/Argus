import asyncio
import json
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import BinaryIO
from uuid import UUID

from app.integrations.git import SnapshotError
from app.modules.indexing.chunking import chunk_source
from app.modules.indexing.languages import detect_language
from app.modules.indexing.parsing import parse_source

PROCESSING_VERSION = 1
_BACKEND = Path(__file__).resolve().parents[3]
_FAILURES = {
    "parse": "Could not parse source file",
    "chunk": "Could not tokenize source file",
}
_WORKER_FAILURE = "Could not process source file"


@asynccontextmanager
async def source_processor(
    branch_id: UUID, sha: str
) -> AsyncIterator[asyncio.subprocess.Process]:
    """Keep native work outside the API process and reuse the tokenizer for the scan."""
    launch = asyncio.create_task(
        asyncio.create_subprocess_exec(
            sys.executable,
            "-E",
            "-s",
            "-B",
            "-u",
            "-m",
            "app.modules.indexing.processor",
            str(branch_id),
            sha,
            cwd=_BACKEND,
            env={},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=1024,
        )
    )
    try:
        process = await asyncio.shield(launch)
    except asyncio.CancelledError:
        # Subprocess creation may already have started when the scan is cancelled.
        with suppress(OSError):
            await _stop(await launch)
        raise
    except OSError:
        raise SnapshotError(_WORKER_FAILURE) from None

    try:
        yield process
    finally:
        cleanup = asyncio.create_task(_stop(process))
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            await cleanup
            raise


async def _stop(process: asyncio.subprocess.Process) -> None:
    assert process.stdin is not None and process.stdout is not None
    with suppress(ProcessLookupError):
        process.kill()
    process.stdin.close()
    while await process.stdout.read(1024):
        pass
    await process.wait()


async def process_blob(
    process: asyncio.subprocess.Process, path: str, source: bytes
) -> tuple[int, int]:
    assert process.stdin is not None and process.stdout is not None
    try:
        process.stdin.write(json.dumps([path, len(source)]).encode("ascii") + b"\n")
        process.stdin.write(source)
        await process.stdin.drain()
        response = json.loads(await process.stdout.readline())
        if isinstance(response, str) and response in _FAILURES:
            raise SnapshotError(_FAILURES[response])
        if (
            isinstance(response, list)
            and len(response) == 2
            and type(response[0]) is int
            and 0 <= response[0] <= len(source)
            and type(response[1]) is int
            and response[1] in (0, 1)
        ):
            return response[0], response[1]
    except (OSError, ValueError):
        raise SnapshotError(_WORKER_FAILURE) from None
    raise SnapshotError(_WORKER_FAILURE)


def _process_file(
    branch_id: UUID, sha: str, path: str, source: bytes
) -> tuple[int, int] | str:
    try:
        language = detect_language(path)
        if language is None:
            return "parse"
        parsed = parse_source(language, source)
    except Exception:  # noqa: BLE001 - never send native parser diagnostics
        return "parse"
    try:
        count = sum(1 for _ in chunk_source(branch_id, sha, path, source, parsed))
    except Exception:  # noqa: BLE001 - never send tokenizer diagnostics or source
        return "chunk"
    return count, int(parsed.needs_text_fallback)


def _serve(branch_id: UUID, sha: str, reader: BinaryIO, writer: BinaryIO) -> None:
    for header in reader:
        path, size = json.loads(header)
        source = reader.read(size)
        if len(source) != size:
            return
        result = _process_file(branch_id, sha, path, source)
        del source
        writer.write(json.dumps(result).encode("ascii") + b"\n")
        writer.flush()


if __name__ == "__main__":
    _serve(UUID(sys.argv[1]), sys.argv[2], sys.stdin.buffer, sys.stdout.buffer)
