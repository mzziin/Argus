from typing import Literal
from uuid import UUID

from pydantic import BaseModel, field_validator

from app.integrations.github import validate_branch


class AddRepository(BaseModel):
    url: str
    branch: str | None = None

    @field_validator("branch")
    @classmethod
    def branch_name(cls, value: str | None) -> str | None:
        return validate_branch(value) if value is not None else None


class RepositoryDiscovery(BaseModel):
    canonical_url: str
    default_branch: str
    branches: list[str]
    next_page: int | None


class RepositoryAssociation(BaseModel):
    association_id: UUID
    canonical_url: str
    branch: str
    available: bool
    index_ready: Literal[False] = False


class AddedRepository(RepositoryAssociation):
    target_sha: str
