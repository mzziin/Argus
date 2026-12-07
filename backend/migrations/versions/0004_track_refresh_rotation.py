"""Track refresh-token consumption and enforce one current token per session."""

import sqlalchemy as sa
from alembic import op

revision = "0004_track_refresh_rotation"
down_revision = "0003_create_device_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "refresh_tokens",
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "uq_refresh_tokens_current_session",
        "refresh_tokens",
        ["session_id"],
        unique=True,
        postgresql_where=sa.text("consumed_at IS NULL"),
    )


def downgrade() -> None:
    # Revoke rotated sessions before dropping the history that protects them from replay.
    op.execute(
        "UPDATE refresh_sessions SET revoked_at = CURRENT_TIMESTAMP "
        "WHERE revoked_at IS NULL AND EXISTS ("
        "SELECT 1 FROM refresh_tokens WHERE session_id = refresh_sessions.id "
        "AND consumed_at IS NOT NULL)"
    )
    op.execute("DELETE FROM refresh_tokens WHERE consumed_at IS NOT NULL")
    op.drop_index("uq_refresh_tokens_current_session", table_name="refresh_tokens")
    op.drop_column("refresh_tokens", "consumed_at")
