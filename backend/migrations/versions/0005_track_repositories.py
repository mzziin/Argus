"""Persist verified repository identities, tracked branches, and user associations."""

import sqlalchemy as sa
from alembic import op

revision = "0005_track_repositories"
down_revision = "0004_track_refresh_rotation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "github_repositories",
        sa.Column("github_id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("canonical_url", sa.Text(), nullable=False),
        sa.Column("default_branch", sa.Text(), nullable=False),
        sa.Column("suspended_at", sa.DateTime(timezone=True)),
        sa.Column("identity_changed_at", sa.DateTime(timezone=True)),
    )
    op.create_table(
        "github_repository_bindings",
        sa.Column("url_key", sa.Text(), primary_key=True),
        sa.Column(
            "github_id",
            sa.BigInteger(),
            sa.ForeignKey("github_repositories.github_id"),
            nullable=False,
        ),
        sa.Column("changed_at", sa.DateTime(timezone=True)),
    )
    op.create_table(
        "tracked_branches",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "github_id",
            sa.BigInteger(),
            sa.ForeignKey("github_repositories.github_id"),
            nullable=False,
        ),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("target_sha", sa.Text(), nullable=False),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("suspended_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("github_id", "name", name="uq_tracked_branch_identity"),
    )
    op.create_table(
        "user_repositories",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "user_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "branch_id", sa.Uuid(), sa.ForeignKey("tracked_branches.id"), nullable=False
        ),
        sa.UniqueConstraint("user_id", "branch_id", name="uq_user_repository_branch"),
    )


def downgrade() -> None:
    op.drop_table("user_repositories")
    op.drop_table("tracked_branches")
    op.drop_table("github_repository_bindings")
    op.drop_table("github_repositories")
