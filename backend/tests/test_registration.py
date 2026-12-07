import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from sqlalchemy import select, text

from app.main import app
from app.modules.auth import rate_limit, router
from app.modules.auth.schemas import RegistrationRequest
from app.modules.users.models import User


@pytest.fixture
def no_database(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POSTGRES_DB", "unused_db")
    monkeypatch.setenv("POSTGRES_USER", "unused_user")
    monkeypatch.setenv("POSTGRES_PASSWORD", "unused_password")


def test_concurrent_registration_preserves_the_winners_password(
    migrated_database: str,
) -> None:
    email = f"{uuid4().hex}@example.com"
    passwords = ["  Árguș with spaces  ", "  A different password  "]

    async def check_registration() -> None:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client,
        ):
            async with (
                asyncio.TaskGroup() as group,
                app.state.session_factory() as blocker,
                blocker.begin(),
            ):
                # Release both inserts only after they have reached PostgreSQL.
                await blocker.execute(text("LOCK TABLE users IN SHARE MODE"))
                requests = [
                    group.create_task(
                        client.post(
                            "/auth/register",
                            json={"email": address, "password": password},
                        )
                    )
                    for address, password in zip(
                        (f"  {email.upper()}  ", email), passwords, strict=True
                    )
                ]
                waiting_inserts = text(
                    "SELECT count(*) FROM pg_locks WHERE relation = 'users'::regclass "
                    "AND mode = 'RowExclusiveLock' AND NOT granted"
                )
                async with asyncio.timeout(10):
                    while await blocker.scalar(waiting_inserts) != 2:
                        await asyncio.sleep(0.01)

            responses = [request.result() for request in requests]
            statuses = [response.status_code for response in responses]
            assert sorted(statuses) == [204, 409]
            winner = statuses.index(204)
            assert responses[winner].content == b""

            async with app.state.session_factory() as session:
                accounts = (
                    await session.scalars(select(User).where(User.email == email))
                ).all()
                assert len(accounts) == 1
                password_hash = accounts[0].password_hash

        assert password_hash.startswith("$argon2id$")
        hasher = PasswordHasher()
        assert hasher.verify(password_hash, passwords[winner])
        with pytest.raises(VerifyMismatchError):
            hasher.verify(password_hash, passwords[1 - winner])

    asyncio.run(check_registration())


@pytest.mark.parametrize("length", [15, 128])
def test_password_boundaries_preserve_spaces_and_unicode(length: int) -> None:
    password = " " + "é" * (length - 2) + " "
    request = RegistrationRequest(email="user@example.com", password=password)
    assert request.password.get_secret_value() == password


@pytest.mark.parametrize(
    ("email", "password"),
    [
        ("user@example.com", "short-password"),
        ("user@example.com", "é" * 129),
        ("invalid-email", "private long password"),
    ],
)
def test_invalid_registration_redacts_input(
    email: str, password: str, no_database: None, caplog: pytest.LogCaptureFixture
) -> None:
    async def check_registration() -> None:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client,
        ):
            response = await client.post(
                "/auth/register", json={"email": email, "password": password}
            )
        assert response.status_code == 422
        assert response.json() == {
            "detail": [{"loc": [], "msg": "Invalid request", "type": "invalid_request"}]
        }
        assert password not in response.text
        assert password not in caplog.text

    asyncio.run(check_registration())


def test_registration_throttles_before_work_and_recovers(
    no_database: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 100.0
    monkeypatch.setattr(rate_limit, "monotonic", lambda: now)
    register = AsyncMock(return_value=True)
    monkeypatch.setattr(router, "register_user", register)

    async def check_limit() -> None:
        nonlocal now
        transport = httpx.ASGITransport(app=app, client=("192.0.2.1", 54321))
        payload = {"email": "user@example.com", "password": "a test-only password"}
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=transport, base_url="http://test") as client,
        ):
            for attempt in range(rate_limit.ATTEMPTS_PER_WINDOW):
                response = await client.post(
                    "/auth/register",
                    json=payload,
                    headers={"X-Forwarded-For": f"203.0.113.{attempt}"},
                )
                assert response.status_code == 204
            response = await client.post(
                "/auth/register",
                json=payload,
                headers={"X-Forwarded-For": "203.0.113.200"},
            )
            assert response.status_code == 429
            assert response.headers["Retry-After"] == str(rate_limit.WINDOW_SECONDS)
            assert register.await_count == rate_limit.ATTEMPTS_PER_WINDOW

            now += rate_limit.WINDOW_SECONDS
            response = await client.post("/auth/register", json=payload)
            assert response.status_code == 204

    asyncio.run(check_limit())


def test_limiter_bounds_tracked_clients_and_expires_old_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 100.0
    monkeypatch.setattr(rate_limit, "monotonic", lambda: now)
    monkeypatch.setattr(rate_limit, "MAX_TRACKED_CLIENTS", 2)
    limiter = rate_limit.AuthAttemptLimiter()

    assert limiter.retry_after("192.0.2.1") is None
    assert limiter.retry_after("192.0.2.2") is None
    assert limiter.retry_after("192.0.2.3") == rate_limit.WINDOW_SECONDS
    now += rate_limit.WINDOW_SECONDS
    assert limiter.retry_after("192.0.2.3") is None
