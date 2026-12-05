from pathlib import Path

import pytest

from app.core.config import Settings


def test_settings_read_dotenv_and_prefer_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for field in Settings.model_fields:
        monkeypatch.delenv(field.upper(), raising=False)

    dotenv = tmp_path / ".env"
    password = "test:p@ss%/?#"
    dotenv.write_text(
        "POSTGRES_DB=dev_db\n"
        "POSTGRES_USER=dotenv_user\n"
        f"POSTGRES_PASSWORD='{password}'\n"
        "ARGUS_TEST_DB=test_db\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("POSTGRES_USER", "environment_user")

    settings = Settings(_env_file=dotenv)
    url = settings.database_url

    assert url.drivername == "postgresql+asyncpg"
    assert url.database == "dev_db"
    assert url.username == "environment_user"
    assert url.password == password
    assert (url.host, url.port) == ("127.0.0.1", 5432)
    assert settings.argus_test_db == "test_db"
    assert password not in str(url)
