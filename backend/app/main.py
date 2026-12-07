from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from anyio import CapacityLimiter
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.core.config import APISettings
from app.core.database import lifespan as database_lifespan
from app.modules.auth.rate_limit import AuthAttemptLimiter
from app.modules.auth.router import router as auth_router
from app.modules.auth.service import (
    MAX_CONCURRENT_PASSWORD_OPERATIONS,
    create_dummy_hash,
)
from app.modules.users.router import router as users_router


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = APISettings()
    app.state.jwt_signing_key = bytes.fromhex(
        settings.argus_jwt_secret.get_secret_value()
    )
    app.state.auth_attempts = AuthAttemptLimiter()
    app.state.password_limiter = CapacityLimiter(MAX_CONCURRENT_PASSWORD_OPERATIONS)
    app.state.dummy_password_hash = await create_dummy_hash(app.state.password_limiter)
    async with database_lifespan(app, settings):
        yield


app = FastAPI(title="Argus", lifespan=lifespan)
app.include_router(auth_router)
app.include_router(users_router)


@app.exception_handler(RequestValidationError)
async def invalid_request(
    _request: Request, _error: RequestValidationError
) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={
            "detail": [{"loc": [], "msg": "Invalid request", "type": "invalid_request"}]
        },
    )
