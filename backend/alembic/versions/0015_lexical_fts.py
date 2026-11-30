"""Lexical search: PostgreSQL full-text index for BM25-equivalent ranking

Adds an expression GIN index used by the PostgreSQL lexical path in
``app.services.search_service``. SQLite tests keep using the Python BM25
fallback, so this migration is PostgreSQL-only by design.
"""
from typing import Sequence, Union

from alembic import op

revision: str = "0015_lexical_fts"
down_revision: Union[str, None] = "0014_rag_metadata"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_document_chunks_text_fts "
        "ON document_chunks USING gin "
        "(to_tsvector('english', coalesce(text, '')))"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_document_chunks_org_document "
        "ON document_chunks (organization_id, document_id)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_document_chunks_text_fts")
    op.execute("DROP INDEX IF EXISTS ix_document_chunks_org_document")
