from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_session
from app.modules.auth.rate_limit import limit_auth_attempts
from app.modules.auth.schemas import RegistrationRequest
from app.modules.auth.service import register_user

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
