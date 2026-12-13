from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, Text, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class IngestionAttempt(Base):
    __tablename__ = "ingestion_attempts"
    __table_args__ = (
        CheckConstraint(
            "state IN ('queued', 'running', 'ingested', 'failed', 'interrupted')",
            name="ck_ingestion_state",
        ),
        Index(
            "uq_active_ingestion_branch",
            "branch_id",
            unique=True,
            postgresql_where=text("state IN ('queued', 'running')"),
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    branch_id: Mapped[UUID] = mapped_column(
        ForeignKey("tracked_branches.id"), index=True
    )
    target_sha: Mapped[str] = mapped_column(Text)
    policy_version: Mapped[int] = mapped_column(Integer)
    processing_version: Mapped[int | None] = mapped_column(Integer)
    chunk_count: Mapped[int | None] = mapped_column(Integer)
    fallback_file_count: Mapped[int | None] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(Text)
    stage: Mapped[str] = mapped_column(Text)
    tracked_count: Mapped[int | None] = mapped_column(Integer)
    eligible_count: Mapped[int | None] = mapped_column(Integer)
    failure_reason: Mapped[str | None] = mapped_column(Text)


class SnapshotFile(Base):
    __tablename__ = "snapshot_files"

    ingestion_id: Mapped[UUID] = mapped_column(
        ForeignKey("ingestion_attempts.id", ondelete="CASCADE"), primary_key=True
    )
    entry_number: Mapped[int] = mapped_column(Integer, primary_key=True)
    path: Mapped[str] = mapped_column(Text)
    blob_id: Mapped[str] = mapped_column(Text)
    size: Mapped[int] = mapped_column(Integer)
