"""Record the processing version and counts for source ingestion."""

import sqlalchemy as sa
from alembic import op

revision = "0007_record_source_processing"
down_revision = "0006_record_snapshot_manifests"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("ingestion_attempts", sa.Column("processing_version", sa.Integer()))
    op.add_column("ingestion_attempts", sa.Column("chunk_count", sa.Integer()))
    op.add_column("ingestion_attempts", sa.Column("fallback_file_count", sa.Integer()))


def downgrade() -> None:
    op.drop_column("ingestion_attempts", "fallback_file_count")
    op.drop_column("ingestion_attempts", "chunk_count")
    op.drop_column("ingestion_attempts", "processing_version")
