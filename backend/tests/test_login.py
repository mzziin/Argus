import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import jwt
import pytest
from argon2 import PasswordHasher
from pydantic import ValidationError
from sqlalchemy import select

from app.core.config import APISettings
from app.main import app
from app.modules.auth import rate_limit, router
from app.modules.auth.models import RefreshSession, RefreshToken


@asynccontextmanager
async def api_client() -> AsyncIterator[httpx.AsyncClient]:
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client,
    ):
        yield client


async def register(client: httpx.AsyncClient) -> dict[str, str]:
    credentials = {
        "email": f"{uuid4().hex}@example.com",
        "password": "  Árguș password  ",
    }
    response = await client.post("/auth/register", json=credentials)
    assert response.status_code == 204
    return credentials


def test_login_creates_independent_sessions_and_resolves_each_user(
    migrated_database: str,
) -> None:
    async def check() -> None:
        async with api_client() as client:
            first = await register(client)
            second = await register(client)
            profiles = []
            refresh_tokens = []
            access_tokens = []
            issued_at = datetime.now(UTC)
            for credentials in (first, first, second):
                login = await client.post(
                    "/auth/login",
                    json={**credentials, "email": f" {credentials['email'].upper()} "},
                )
                assert login.status_code == 200
                assert login.headers["Cache-Control"] == "no-store"
                pair = login.json()
                assert set(pair) == {
                    "token_type",
                    "expires_in",
                    "access_token",
                    "refresh_token",
                }
                assert pair["token_type"] == "bearer"
                assert pair["expires_in"] == 900
                access_tokens.append(pair["access_token"])
                refresh_tokens.append(pair["refresh_token"])
                profile = await client.get(
                    "/users/me",
                    headers={"Authorization": f"Bearer {pair['access_token']}"},
                )
                assert profile.status_code == 200
                assert profile.json() == {
                    "id": str(UUID(profile.json()["id"])),
                    "email": credentials["email"],
                }
                profiles.append(profile.json())

            assert profiles[0] == profiles[1]
            assert profiles[0]["id"] != profiles[2]["id"]
            assert len(set(access_tokens)) == len(set(refresh_tokens)) == 3
            claims = jwt.decode(
                access_tokens[0],
                app.state.jwt_signing_key,
                algorithms=["HS256"],
                issuer="argus",
                audience="argus-api",
            )
            assert claims["exp"] - claims["iat"] == 900
            assert claims["sub"] == profiles[0]["id"]

            digests = [sha256(token.encode()).digest() for token in refresh_tokens]
            async with app.state.session_factory() as session:
                rows = (
                    await session.execute(
                        select(RefreshToken.digest, RefreshSession)
                        .join(
                            RefreshSession, RefreshToken.session_id == RefreshSession.id
                        )
                        .where(
                            RefreshSession.user_id.in_(
                                [UUID(profile["id"]) for profile in profiles]
                            )
                        )
                    )
                ).all()
            sessions = dict(rows)
            assert sessions.keys() == set(digests)
            assert len({device.id for device in sessions.values()}) == 3
            for digest, profile in zip(digests, profiles, strict=True):
                device = sessions[digest]
                assert device.user_id == UUID(profile["id"])
                assert device.revoked_at is None
                assert device.inactivity_expires_at >= issued_at + timedelta(days=30)
                assert (
                    device.absolute_expires_at - device.inactivity_expires_at
                    == timedelta(days=335)
                )

    asyncio.run(check())


def test_login_uses_dummy_hash_and_returns_the_same_credential_error(
    migrated_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    hashes: list[str] = []
    verify = PasswordHasher.verify

    def capture_verification(
        hasher: PasswordHasher, password_hash: str, password: str
    ) -> bool:
        hashes.append(password_hash)
        return verify(hasher, password_hash, password)

    monkeypatch.setattr(PasswordHasher, "verify", capture_verification)

    async def check() -> None:
        async with api_client() as client:
            credentials = await register(client)
            invalid_password = {**credentials, "password": "an incorrect password"}
            unknown_email = {**invalid_password, "email": f"{uuid4().hex}@example.com"}
            wrong = await client.post("/auth/login", json=invalid_password)
            unknown = await client.post("/auth/login", json=unknown_email)
            assert wrong.status_code == unknown.status_code == 401
            assert wrong.json() == unknown.json() == {"detail": "Invalid credentials"}
            assert len(hashes) == 2
            assert hashes[0] != hashes[1] == app.state.dummy_password_hash

    asyncio.run(check())


def test_users_me_rejects_invalid_tokens_and_challenges_for_bearer(
    migrated_database: str,
) -> None:
    async def check() -> None:
        async with api_client() as client:
            login = await client.post("/auth/login", json=await register(client))
            assert login.status_code == 200
            access_token = login.json()["access_token"]
            key = app.state.jwt_signing_key
            claims = jwt.decode(
                access_token, key, algorithms=["HS256"], audience="argus-api"
            )
            now = datetime.now(UTC)
            header, payload, signature = access_token.split(".")
            changed_signature = ("B" if signature.startswith("A") else "A") + signature[
                1:
            ]
            invalid = [
                f"{header}.{payload}.{changed_signature}",
                login.json()["refresh_token"],
                jwt.encode(claims, key + key, algorithm="HS384"),
            ]
            for change in (
                {"iat": now - timedelta(minutes=16), "exp": now - timedelta(minutes=1)},
                {"iat": now + timedelta(minutes=1)},
                {"iss": "different-issuer"},
                {"aud": "different-audience"},
                {"aud": ["argus-api"]},
                {"sub": "invalid-user-id"},
                {"sub": str(uuid4())},
            ):
                invalid.append(jwt.encode(claims | change, key, algorithm="HS256"))
            invalid.append(jwt.encode({**claims, "iat": None}, key, algorithm="HS256"))

            for token in [None, *invalid]:
                headers = (
                    {"Authorization": f"Bearer {token}"} if token is not None else {}
                )
                response = await client.get("/users/me", headers=headers)
                assert response.status_code == 401
                assert response.headers["WWW-Authenticate"] == "Bearer"
                assert response.json() == {"detail": "Invalid credentials"}

    asyncio.run(check())


@pytest.mark.parametrize("secret", [None, "", "short-secret", "z" * 64, "a" * 65])
def test_api_startup_requires_valid_signing_secret(
    secret: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(APISettings.model_config, "env_file", None)
    monkeypatch.setenv("POSTGRES_DB", "unused_db")
    monkeypatch.setenv("POSTGRES_USER", "unused_user")
    monkeypatch.setenv("POSTGRES_PASSWORD", "unused_password")
    if secret is None:
        monkeypatch.delenv("ARGUS_JWT_SECRET", raising=False)
    else:
        monkeypatch.setenv("ARGUS_JWT_SECRET", secret)

    async def start() -> None:
        async with app.router.lifespan_context(app):
            pytest.fail("Startup accepted an invalid signing secret")

    with pytest.raises(ValidationError, match="argus_jwt_secret") as error:
        asyncio.run(start())
    if secret:
        assert secret not in str(error.value)


def test_login_and_registration_share_the_attempt_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("POSTGRES_DB", "unused_db")
    monkeypatch.setenv("POSTGRES_USER", "unused_user")
    monkeypatch.setenv("POSTGRES_PASSWORD", "unused_password")
    now = 100.0
    monkeypatch.setattr(rate_limit, "monotonic", lambda: now)
    login_user = AsyncMock(return_value=None)
    monkeypatch.setattr(router, "login_user", login_user)
    monkeypatch.setattr(router, "register_user", AsyncMock(return_value=True))

    async def check() -> None:
        nonlocal now
        async with api_client() as client:
            credentials = await register(client)
            for _ in range(rate_limit.ATTEMPTS_PER_WINDOW - 1):
                response = await client.post("/auth/login", json=credentials)
                assert response.status_code == 401
            limited = await client.post("/auth/login", json=credentials)
            assert limited.status_code == 429
            assert limited.headers["Retry-After"] == str(rate_limit.WINDOW_SECONDS)
            assert login_user.await_count == rate_limit.ATTEMPTS_PER_WINDOW - 1
            now += rate_limit.WINDOW_SECONDS
            response = await client.post("/auth/login", json=credentials)
            assert response.status_code == 401
            assert login_user.await_count == rate_limit.ATTEMPTS_PER_WINDOW

    asyncio.run(check())
