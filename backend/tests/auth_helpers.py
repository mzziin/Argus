from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx

from app.main import app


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
