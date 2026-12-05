import asyncio
import os
import socket
import subprocess
import sys
from contextlib import aclosing
from pathlib import Path

import pytest
from fastapi import Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.database import get_session
from app.main import app

BACKEND_ROOT = Path(__file__).resolve().parents[1]


def _select_test_database(settings: Settings) -> str:
    database = settings.argus_test_db
    if not database or not database.strip():
        raise ValueError(
            "Set ARGUS_TEST_DB in backend/.env before running migration tests."
        )
    if database == settings.postgres_db:
        raise ValueError("ARGUS_TEST_DB must differ from POSTGRES_DB.")
    return database


@pytest.fixture
def migration_database(monkeypatch: pytest.MonkeyPatch) -> str:
    database = _select_test_database(Settings())
    # Settings treats environment names case insensitively.
    for variable in list(os.environ):
        if variable.casefold() == "postgres_db":
            monkeypatch.delenv(variable)
    monkeypatch.setenv("POSTGRES_DB", database)
    return database


def _upgrade() -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=BACKEND_ROOT,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


@pytest.mark.parametrize(
    ("test_database", "message"),
    [(None, "Set ARGUS_TEST_DB"), ("dev_db", "ARGUS_TEST_DB must differ")],
)
def test_migration_guard_requires_a_separate_test_database(
    test_database: str | None, message: str
) -> None:
    settings = Settings(
        _env_file=None,
        postgres_db="dev_db",
        postgres_user="dev_user",
        postgres_password="test_password",
        argus_test_db=test_database,
    )
    with pytest.raises(ValueError, match=message):
        _select_test_database(settings)


def test_upgrade_enables_pgvector_and_can_be_repeated(migration_database: str) -> None:
    async def check_database() -> None:
        async with app.router.lifespan_context(app):
            request = Request({"type": "http", "app": app})
            async with aclosing(get_session(request)) as sessions:
                session = await anext(sessions)
                assert isinstance(session, AsyncSession)
                assert (
                    await session.scalar(text("SELECT current_database()"))
                    == migration_database
                )
                assert await session.scalar(
                    text("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
                )
                assert (
                    await session.scalar(
                        text("SELECT version_num FROM alembic_version")
                    )
                    == "0001_enable_vector"
                )
            assert not session.in_transaction()

    for _ in range(2):
        result = _upgrade()
        assert result.returncode == 0, result.stdout + result.stderr
        asyncio.run(check_database())


def test_upgrade_reports_invalid_settings_without_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    invalid_port = "invalid_port_should_not_appear_in_output"
    monkeypatch.setenv("POSTGRES_PORT", invalid_port)

    result = _upgrade()
    output = result.stdout + result.stderr

    assert result.returncode != 0
    assert "Invalid PostgreSQL settings" in output
    assert "postgres_port" in output
    assert invalid_port not in output


def test_upgrade_reports_an_unreachable_server_without_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    username = "private_test_role"
    password = "fake_test_credential"
    monkeypatch.setenv("POSTGRES_DB", "unused_db")
    monkeypatch.setenv("POSTGRES_USER", username)
    monkeypatch.setenv("POSTGRES_PASSWORD", password)
    monkeypatch.setenv("POSTGRES_HOST", "127.0.0.1")

    with socket.socket() as unavailable:
        unavailable.bind(("127.0.0.1", 0))
        monkeypatch.setenv("POSTGRES_PORT", str(unavailable.getsockname()[1]))
        result = _upgrade()

    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert "Could not connect to PostgreSQL" in output
    assert username not in output
    assert password not in output


def test_upgrade_redacts_bad_database_credentials(
    migration_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    username = "invalid_argus_migration_role"
    password = "fake_invalid_credential"
    monkeypatch.setenv("POSTGRES_USER", username)
    monkeypatch.setenv("POSTGRES_PASSWORD", password)

    result = _upgrade()
    output = result.stdout + result.stderr

    assert result.returncode != 0
    assert "Could not connect to PostgreSQL" in output
    assert username not in output
    assert password not in output
