from uuid import UUID

from pydantic import BaseModel


class AccountResponse(BaseModel):
    id: UUID
    email: str
