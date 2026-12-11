from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_session
from app.integrations.github import (
    GitHubNotFound,
    GitHubUnavailable,
    RepositoryName,
    parse_repository_url,
)
from app.modules.auth.dependencies import get_current_user
from app.modules.repositories.schemas import (
    AddedRepository,
    AddRepository,
    RepositoryAssociation,
    RepositoryDiscovery,
)
from app.modules.repositories.service import RepositoryService
from app.modules.users.models import User

router = APIRouter(prefix="/repositories", tags=["repositories"])


async def user_id_for_repository(
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> UUID:
    user_id = user.id
    await session.rollback()
    return user_id


def repository_service(request: Request) -> RepositoryService:
    return request.app.state.repositories


UserID = Annotated[UUID, Depends(user_id_for_repository)]
Repositories = Annotated[RepositoryService, Depends(repository_service)]


def _repository_name(url: str) -> RepositoryName:
    try:
        return parse_repository_url(url)
    except ValueError as error:
        raise HTTPException(422, "Expected an HTTPS GitHub repository URL") from error


@router.get("/discover")
async def discover(
    url: str,
    _user_id: UserID,
    service: Repositories,
    page: Annotated[int, Query(gt=0)] = 1,
) -> RepositoryDiscovery:
    return await service.discover(_repository_name(url), page)


@router.post("")
async def add_repository(
    payload: AddRepository, user_id: UserID, service: Repositories
) -> AddedRepository:
    return await service.add(user_id, _repository_name(payload.url), payload.branch)


@router.get("")
async def list_repositories(
    user_id: UserID, service: Repositories
) -> list[RepositoryAssociation]:
    return await service.list_associations(user_id)


@router.delete("/{association_id}", status_code=204, response_class=Response)
async def remove_repository(
    association_id: UUID, user_id: UserID, service: Repositories
) -> None:
    if not await service.remove(user_id, association_id):
        raise HTTPException(404, "Repository association not found")


async def github_not_found(_request: Request, _error: GitHubNotFound) -> Response:
    return JSONResponse(
        {"detail": "Public repository or branch not found"}, status_code=404
    )


async def github_unavailable(_request: Request, _error: GitHubUnavailable) -> Response:
    return JSONResponse(
        {"detail": "GitHub verification unavailable. Retry later."},
        status_code=503,
        headers={"Retry-After": "60"},
    )
