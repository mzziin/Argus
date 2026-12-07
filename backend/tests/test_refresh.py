import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.main import app
from app.modules.auth import service
from app.modules.auth.models import RefreshSession, RefreshToken
from app.modules.auth.schemas import TokenPair
from app.modules.auth.tokens import issue_access_token, refresh_token_digest
from tests.auth_helpers import api_client, register


async def sign_in(client: httpx.AsyncClient, credentials: dict[str, str]) -> TokenPair:
    response = await client.post("/auth/login", json=credentials)
    assert response.status_code == 200
    return TokenPair.model_validate(response.json())


async def token_request(
    client: httpx.AsyncClient, path: str, token: str
) -> httpx.Response:
    return await client.post(f"/auth/{path}", json={"refresh_token": token})


async def stored_token(
    session: AsyncSession, token: str
) -> tuple[RefreshToken, RefreshSession]:
    record = await session.get(RefreshToken, refresh_token_digest(token))
    assert record is not None
    device = await session.get(RefreshSession, record.session_id)
    assert device is not None
    return record, device


async def race(
    client: httpx.AsyncClient, token: str, second_path: str
) -> list[httpx.Response]:
    async with (
        asyncio.TaskGroup() as group,
        app.state.session_factory() as blocker,
        blocker.begin(),
    ):
        # Wait until both requests have reached PostgreSQL on separate connections.
        await blocker.execute(text("LOCK TABLE refresh_sessions IN EXCLUSIVE MODE"))
        requests = [
            group.create_task(token_request(client, path, token))
            for path in ("refresh", second_path)
        ]
        waiting = text(
            "SELECT count(DISTINCT pid) FROM pg_locks "
            "WHERE relation = 'refresh_sessions'::regclass AND mode = 'RowShareLock' AND NOT granted"
        )
        async with asyncio.timeout(10):
            while await blocker.scalar(waiting) != 2:
                await asyncio.sleep(0.01)
    return [request.result() for request in requests]


def test_concurrent_refresh_revokes_only_the_replayed_device(
    migrated_database: str,
) -> None:
    async def check() -> None:
        async with api_client() as client:
            credentials = await register(client)
            first = await sign_in(client, credentials)
            second = await sign_in(client, credentials)
            responses = await race(client, first.refresh_token, "refresh")
            assert sorted(response.status_code for response in responses) == [200, 401]
            success = next(
                response for response in responses if response.status_code == 200
            )
            assert success.headers["Cache-Control"] == "no-store"
            replacement = TokenPair.model_validate(success.json())
            assert replacement.expires_in == 900
            assert replacement.refresh_token != first.refresh_token

            async with app.state.session_factory() as session:
                old_token, device = await stored_token(session, first.refresh_token)
                new_token, _ = await stored_token(session, replacement.refresh_token)
                assert old_token.consumed_at is not None
                assert device.revoked_at is not None
                assert new_token.session_id == old_token.session_id
                assert new_token.consumed_at is None

            failure = await token_request(client, "refresh", replacement.refresh_token)
            assert failure.status_code == 401
            assert failure.json() == {"detail": "Invalid credentials"}
            assert (
                await token_request(client, "refresh", second.refresh_token)
            ).status_code == 200

    asyncio.run(check())


def test_replaying_a_lost_response_after_restart_revokes_its_successor(
    migrated_database: str,
) -> None:
    async def check() -> None:
        async with api_client() as client:
            credentials = await register(client)
            original = await sign_in(client, credentials)
            other = await sign_in(client, credentials)
            # Keep a copy for verification while the simulated client retries its original token.
            lost = await token_request(client, "refresh", original.refresh_token)
            assert lost.status_code == 200
            successor = lost.json()["refresh_token"]

        async with api_client() as restarted:
            assert (
                await token_request(restarted, "refresh", "unknown-token")
            ).status_code == 401
            assert (
                await token_request(restarted, "refresh", original.refresh_token)
            ).status_code == 401
            assert (
                await token_request(restarted, "refresh", successor)
            ).status_code == 401
            assert (
                await token_request(restarted, "refresh", other.refresh_token)
            ).status_code == 200

    asyncio.run(check())


@pytest.mark.parametrize("absolute_days", [5, 90])
def test_refresh_extends_inactivity_up_to_original_deadline(
    migrated_database: str, absolute_days: int
) -> None:
    async def check() -> None:
        async with api_client() as client:
            login = await sign_in(client, await register(client))
            now = datetime.now(UTC)
            absolute = now + timedelta(days=absolute_days)
            async with app.state.session_factory() as session, session.begin():
                _, device = await stored_token(session, login.refresh_token)
                device.absolute_expires_at = absolute
                device.inactivity_expires_at = now + timedelta(days=1)

            assert (
                await token_request(client, "refresh", login.refresh_token)
            ).status_code == 200
            async with app.state.session_factory() as session:
                original, device = await stored_token(session, login.refresh_token)
                assert original.consumed_at is not None
                assert device.absolute_expires_at == absolute
                assert device.inactivity_expires_at == min(
                    absolute, original.consumed_at + timedelta(days=30)
                )

    asyncio.run(check())


@pytest.mark.parametrize("deadline", ["absolute_expires_at", "inactivity_expires_at"])
def test_refresh_rejects_an_expired_session(
    migrated_database: str, deadline: str
) -> None:
    async def check() -> None:
        async with api_client() as client:
            login = await sign_in(client, await register(client))
            async with app.state.session_factory() as session, session.begin():
                _, device = await stored_token(session, login.refresh_token)
                setattr(device, deadline, datetime.now(UTC) - timedelta(seconds=1))

            response = await token_request(client, "refresh", login.refresh_token)
            assert response.status_code == 401
            async with app.state.session_factory() as session:
                original, _ = await stored_token(session, login.refresh_token)
                assert original.consumed_at is None

    asyncio.run(check())


def test_logout_revokes_a_rotated_session_and_access_tokens_expire_normally(
    migrated_database: str,
) -> None:
    async def check() -> None:
        async with api_client() as client:
            credentials = await register(client)
            original = await sign_in(client, credentials)
            rotation = await token_request(client, "refresh", original.refresh_token)
            assert rotation.status_code == 200
            successor = TokenPair.model_validate(rotation.json())

            unknown_logout = await token_request(client, "logout", "unknown-token")
            assert unknown_logout.status_code == 204
            async with app.state.session_factory() as session:
                _, device = await stored_token(session, successor.refresh_token)
                assert device.revoked_at is None

            for token in (original.refresh_token, original.refresh_token):
                logout = await token_request(client, "logout", token)
                assert logout.status_code == 204
                assert logout.content == unknown_logout.content == b""
            assert (
                await token_request(client, "refresh", successor.refresh_token)
            ).status_code == 401

            for access in (original.access_token, successor.access_token):
                profile = await client.get(
                    "/users/me", headers={"Authorization": f"Bearer {access}"}
                )
                assert profile.status_code == 200
                assert profile.json()["email"] == credentials["email"]
            expired = issue_access_token(
                UUID(profile.json()["id"]),
                app.state.jwt_signing_key,
                datetime.now(UTC) - timedelta(minutes=16),
            )
            response = await client.get(
                "/users/me", headers={"Authorization": f"Bearer {expired}"}
            )
            assert response.status_code == 401

    asyncio.run(check())


def test_logout_racing_refresh_leaves_device_revoked(migrated_database: str) -> None:
    async def check() -> None:
        async with api_client() as client:
            login = await sign_in(client, await register(client))
            rotation, logout = await race(client, login.refresh_token, "logout")
            assert logout.status_code == 204
            assert rotation.status_code in (200, 401)
            if rotation.status_code == 200:
                successor = rotation.json()["refresh_token"]
                assert (
                    await token_request(client, "refresh", successor)
                ).status_code == 401
            assert (
                await token_request(client, "refresh", login.refresh_token)
            ).status_code == 401
            async with app.state.session_factory() as session:
                _, device = await stored_token(session, login.refresh_token)
                assert device.revoked_at is not None

    asyncio.run(check())


def test_failed_rotation_rolls_back_token_consumption(
    migrated_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check() -> None:
        async with api_client() as client:
            credentials = await register(client)
            login = await sign_in(client, credentials)
            other = await sign_in(client, credentials)
            async with app.state.session_factory() as session:
                _, device = await stored_token(session, login.refresh_token)
                deadline = device.inactivity_expires_at

            with monkeypatch.context() as collision:
                collision.setattr(
                    service, "token_urlsafe", lambda _size: other.refresh_token
                )
                with pytest.raises(IntegrityError):
                    await token_request(client, "refresh", login.refresh_token)

            async with app.state.session_factory() as session:
                original, device = await stored_token(session, login.refresh_token)
                assert original.consumed_at is None
                assert device.inactivity_expires_at == deadline
                assert device.revoked_at is None
            assert (
                await token_request(client, "refresh", login.refresh_token)
            ).status_code == 200

    asyncio.run(check())
