"""Record snapshot ingestion attempts and file manifests."""

import sqlalchemy as sa
from alembic import op

revision = "0006_record_snapshot_manifests"
down_revision = "0005_track_repositories"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ingestion_attempts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "branch_id", sa.Uuid(), sa.ForeignKey("tracked_branches.id"), nullable=False
        ),
        sa.Column("target_sha", sa.Text(), nullable=False),
        sa.Column("policy_version", sa.Integer(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("stage", sa.Text(), nullable=False),
        sa.Column("tracked_count", sa.Integer()),
        sa.Column("eligible_count", sa.Integer()),
        sa.Column("failure_reason", sa.Text()),
        sa.CheckConstraint(
            "state IN ('queued', 'running', 'ingested', 'failed', 'interrupted')",
            name="ck_ingestion_state",
        ),
    )
    op.create_index(
        "ix_ingestion_attempts_branch_id", "ingestion_attempts", ["branch_id"]
    )
    op.create_index(
        "uq_active_ingestion_branch",
        "ingestion_attempts",
        ["branch_id"],
        unique=True,
        postgresql_where=sa.text("state IN ('queued', 'running')"),
    )
    op.create_table(
        "snapshot_files",
        sa.Column(
            "ingestion_id",
            sa.Uuid(),
            sa.ForeignKey("ingestion_attempts.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("entry_number", sa.Integer(), primary_key=True),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("blob_id", sa.Text(), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("snapshot_files")
    op.drop_table("ingestion_attempts")
