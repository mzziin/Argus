import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from secrets import token_hex

import pytest

from app.core.config import Settings

BACKEND_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def api_signing_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARGUS_JWT_SECRET", token_hex(32))


@pytest.fixture
def migration_database(monkeypatch: pytest.MonkeyPatch) -> str:
    settings = Settings()
    database = settings.argus_test_db
    if not database or not database.strip():
        raise ValueError(
            "Set ARGUS_TEST_DB in backend/.env before running migration tests."
        )
    if database == settings.postgres_db:
        raise ValueError("ARGUS_TEST_DB must differ from POSTGRES_DB.")

    # Settings treats environment names case insensitively.
    for variable in list(os.environ):
        if variable.casefold() == "postgres_db":
            monkeypatch.delenv(variable)
    monkeypatch.setenv("POSTGRES_DB", database)
    return database


@pytest.fixture
def upgrade_database() -> Callable[[], subprocess.CompletedProcess[str]]:
    def upgrade() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=BACKEND_ROOT,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )

    return upgrade


@pytest.fixture
def migrated_database(
    migration_database: str,
    upgrade_database: Callable[[], subprocess.CompletedProcess[str]],
) -> str:
    result = upgrade_database()
    assert result.returncode == 0, result.stdout + result.stderr
    return migration_database
