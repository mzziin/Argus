from typing import Literal
from uuid import UUID

from pydantic import BaseModel, field_validator

from app.integrations.github import validate_branch
from app.modules.indexing.models import IngestionAttempt

IngestionState = Literal["queued", "running", "ingested", "failed", "interrupted"]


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
    ingestion_id: UUID
    target_sha: str
    state: IngestionState


class IngestionProgress(BaseModel):
    ingestion_id: UUID
    target_sha: str
    state: IngestionState
    stage: str
    tracked_count: int | None
    eligible_count: int | None
    failure_reason: str | None
    index_ready: Literal[False] = False

    @classmethod
    def from_attempt(cls, attempt: IngestionAttempt) -> "IngestionProgress":
        return cls(
            ingestion_id=attempt.id,
            target_sha=attempt.target_sha,
            state=attempt.state,
            stage=attempt.stage,
            tracked_count=attempt.tracked_count,
            eligible_count=attempt.eligible_count,
            failure_reason=attempt.failure_reason,
        )
