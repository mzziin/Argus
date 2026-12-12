import asyncio
import socket
import subprocess
from collections.abc import Callable
from contextlib import aclosing

import pytest
from fastapi import Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.database import get_session
from app.main import app


@pytest.mark.parametrize(
    ("test_database", "message"),
    [(None, "Set ARGUS_TEST_DB"), ("dev_db", "ARGUS_TEST_DB must differ")],
)
def test_migration_guard_requires_a_separate_test_database(
    test_database: str | None,
    message: str,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    monkeypatch.setenv("POSTGRES_DB", "dev_db")
    monkeypatch.setenv("POSTGRES_USER", "dev_user")
    monkeypatch.setenv("POSTGRES_PASSWORD", "test_password")
    monkeypatch.delenv("ARGUS_TEST_DB", raising=False)
    if test_database is not None:
        monkeypatch.setenv("ARGUS_TEST_DB", test_database)
    with pytest.raises(ValueError, match=message):
        request.getfixturevalue("migration_database")


def test_upgrade_enables_pgvector_and_can_be_repeated(
    migration_database: str,
    upgrade_database: Callable[[], subprocess.CompletedProcess[str]],
) -> None:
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
                    == "0006_record_snapshot_manifests"
                )
                assert (
                    await session.scalar(text("SELECT to_regclass('public.users')"))
                    == "users"
                )
            assert not session.in_transaction()

    for _ in range(2):
        result = upgrade_database()
        assert result.returncode == 0, result.stdout + result.stderr
        asyncio.run(check_database())


def test_upgrade_reports_invalid_settings_without_input(
    monkeypatch: pytest.MonkeyPatch,
    upgrade_database: Callable[[], subprocess.CompletedProcess[str]],
) -> None:
    invalid_port = "invalid_port_should_not_appear_in_output"
    monkeypatch.setenv("POSTGRES_PORT", invalid_port)

    result = upgrade_database()
    output = result.stdout + result.stderr

    assert result.returncode != 0
    assert "Invalid PostgreSQL settings" in output
    assert "postgres_port" in output
    assert invalid_port not in output


def test_upgrade_reports_an_unreachable_server_without_credentials(
    monkeypatch: pytest.MonkeyPatch,
    upgrade_database: Callable[[], subprocess.CompletedProcess[str]],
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
        result = upgrade_database()

    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert "Could not connect to PostgreSQL" in output
    assert username not in output
    assert password not in output


def test_upgrade_redacts_bad_database_credentials(
    migration_database: str,
    monkeypatch: pytest.MonkeyPatch,
    upgrade_database: Callable[[], subprocess.CompletedProcess[str]],
) -> None:
    username = "invalid_argus_migration_role"
    password = "fake_invalid_credential"
    monkeypatch.setenv("POSTGRES_USER", username)
    monkeypatch.setenv("POSTGRES_PASSWORD", password)

    result = upgrade_database()
    output = result.stdout + result.stderr

    assert result.returncode != 0
    assert "Could not connect to PostgreSQL" in output
    assert username not in output
    assert password not in output
