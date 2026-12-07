from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_session
from app.modules.auth.rate_limit import limit_auth_attempts
from app.modules.auth.schemas import (
    CredentialsRequest,
    RefreshRequest,
    RegistrationRequest,
    TokenPair,
)
from app.modules.auth.service import (
    login_user,
    logout_device,
    register_user,
    rotate_refresh_token,
)

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post(
    "/register",
    status_code=204,
    response_class=Response,
    dependencies=[Depends(limit_auth_attempts)],
)
async def register(
    credentials: RegistrationRequest,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    created = await register_user(
        session,
        credentials.email,
        credentials.password,
        request.app.state.password_limiter,
    )
    if not created:
        raise HTTPException(status_code=409, detail="Email already registered")


@router.post("/login", dependencies=[Depends(limit_auth_attempts)])
async def login(
    credentials: CredentialsRequest,
    request: Request,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> TokenPair:
    tokens = await login_user(
        session,
        credentials,
        request.app.state.password_limiter,
        request.app.state.dummy_password_hash,
        request.app.state.jwt_signing_key,
    )
    if tokens is None:
        raise HTTPException(status_code=401, detail="Invalid credentials")
    response.headers["Cache-Control"] = "no-store"
    return tokens


@router.post("/refresh")
async def refresh(
    credentials: RefreshRequest,
    request: Request,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> TokenPair:
    tokens = await rotate_refresh_token(
        session, credentials.refresh_token, request.app.state.jwt_signing_key
    )
    if tokens is None:
        raise HTTPException(status_code=401, detail="Invalid credentials")
    response.headers["Cache-Control"] = "no-store"
    return tokens


@router.post("/logout", status_code=204, response_class=Response)
async def logout(
    credentials: RefreshRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    await logout_device(session, credentials.refresh_token)
