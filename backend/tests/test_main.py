import asyncio

import httpx

from app.main import app


def test_openapi_identifies_argus(migrated_database: str) -> None:
    async def check_openapi() -> None:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client,
        ):
            response = await client.get("/openapi.json")

        assert response.status_code == 200
        assert response.json()["info"]["title"] == "Argus"

    asyncio.run(check_openapi())
