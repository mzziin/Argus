from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import BigInteger, DateTime, ForeignKey, Text, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class Repository(Base):
    __tablename__ = "github_repositories"

    github_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=False
    )
    canonical_url: Mapped[str] = mapped_column(Text)
    default_branch: Mapped[str] = mapped_column(Text)
    suspended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    identity_changed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )


class RepositoryBinding(Base):
    __tablename__ = "github_repository_bindings"

    url_key: Mapped[str] = mapped_column(Text, primary_key=True)
    github_id: Mapped[int] = mapped_column(ForeignKey("github_repositories.github_id"))
    changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TrackedBranch(Base):
    __tablename__ = "tracked_branches"
    __table_args__ = (
        UniqueConstraint("github_id", "name", name="uq_tracked_branch_identity"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    github_id: Mapped[int] = mapped_column(ForeignKey("github_repositories.github_id"))
    name: Mapped[str] = mapped_column(Text)
    target_sha: Mapped[str] = mapped_column(Text)
    verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    suspended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class UserRepository(Base):
    __tablename__ = "user_repositories"
    __table_args__ = (
        UniqueConstraint("user_id", "branch_id", name="uq_user_repository_branch"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    branch_id: Mapped[UUID] = mapped_column(ForeignKey("tracked_branches.id"))
