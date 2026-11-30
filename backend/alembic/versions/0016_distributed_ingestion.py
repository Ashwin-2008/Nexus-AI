"""Distributed ingestion: connector checkpoints, job ownership, index outbox

Revision ID: 0016_distributed_ingestion
Revises: 0015_lexical_fts
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0016_distributed_ingestion"
down_revision: Union[str, None] = "0015_lexical_fts"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("data_sources", sa.Column("sync_checkpoint", sa.Text(), nullable=True))
    op.add_column(
        "connector_sync_jobs",
        sa.Column("deleted", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column("connector_sync_jobs", sa.Column("owner_token", sa.String(length=64), nullable=True))
    op.add_column("connector_sync_jobs", sa.Column("idempotency_key", sa.String(length=128), nullable=True))
    op.create_unique_constraint(
        "uq_connector_sync_jobs_source_idem",
        "connector_sync_jobs",
        ["data_source_id", "idempotency_key"],
    )

    op.create_table(
        "index_outbox",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column("ingestion_job_id", sa.Uuid(), nullable=True),
        sa.Column("operation", sa.String(length=16), nullable=False, server_default="upsert"),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="pending"),
        sa.Column("point_ids", sa.Text(), nullable=True),
        sa.Column("chunk_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("content_hash", sa.String(length=64), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("available_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["document_id"], ["documents.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["ingestion_job_id"], ["ingestion_jobs.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_index_outbox_organization_id", "index_outbox", ["organization_id"])
    op.create_index("ix_index_outbox_document_id", "index_outbox", ["document_id"])
    op.create_index("ix_index_outbox_status", "index_outbox", ["status"])
    op.create_index("ix_index_outbox_available_at", "index_outbox", ["available_at"])


def downgrade() -> None:
    op.drop_index("ix_index_outbox_available_at", table_name="index_outbox")
    op.drop_index("ix_index_outbox_status", table_name="index_outbox")
    op.drop_index("ix_index_outbox_document_id", table_name="index_outbox")
    op.drop_index("ix_index_outbox_organization_id", table_name="index_outbox")
    op.drop_table("index_outbox")

    op.drop_constraint("uq_connector_sync_jobs_source_idem", "connector_sync_jobs", type_="unique")
    op.drop_column("connector_sync_jobs", "idempotency_key")
    op.drop_column("connector_sync_jobs", "owner_token")
    op.drop_column("connector_sync_jobs", "deleted")
    op.drop_column("data_sources", "sync_checkpoint")
