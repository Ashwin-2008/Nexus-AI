"""Durable index outbox and PostgreSQL/Qdrant reconciliation.

Vectors are a derived store. PostgreSQL chunk rows are the source of truth, so
recovery never needs the original uploaded file: chunk text and document
metadata are enough to re-embed a missing vector with the same deterministic
point id.

Lifecycle of an outbox row:
    pending        intent committed before any vector write
    vectors_ready  Qdrant upsert succeeded, chunk rows not committed yet
    done           chunk rows committed and every expected point verified
    failed         retries exhausted (needs operator attention)

A crash between any two steps leaves a row the reconciler can reason about.
Rows are only marked done in the same transaction that writes chunk rows, and
reconciliation re-verifies point ids before trusting them.
"""
from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.document import Document, DocumentChunk, DocumentStatus, IngestionJob
from app.models.index_outbox import IndexOutbox
from app.rag.config import RagConfig
from app.rag.embeddings.provider import RagEmbeddingProvider
from app.services.vector_index import get_vector_index

logger = logging.getLogger(__name__)

def _now() -> datetime:
    return datetime.now(timezone.utc)


def create_index_intent(
    db: Session,
    document: Document,
    point_ids: list[str],
    content_hash: str,
    chunk_count: int,
) -> IndexOutbox | None:
    """Commit the intent to index before touching Qdrant."""
    if not settings.index_outbox_enabled:
        return None
    job = (
        db.query(IngestionJob)
        .filter(IngestionJob.document_id == document.id)
        .order_by(IngestionJob.created_at.desc())
        .first()
    )
    row = IndexOutbox(
        organization_id=document.organization_id,
        document_id=document.id,
        ingestion_job_id=job.id if job else None,
        operation="upsert",
        status="pending",
        point_ids=json.dumps(point_ids),
        chunk_count=chunk_count,
        content_hash=content_hash,
        available_at=_now(),
    )
    db.add(row)
    db.commit()
    try:
        from app.rag.observability.metrics import record_index_outbox

        record_index_outbox("pending")
    except Exception:  # noqa: BLE001 - metrics must never affect ingestion
        pass
    return row


def mark_vectors_ready(db: Session, outbox: IndexOutbox | None) -> None:
    if outbox is None:
        return
    row = db.get(IndexOutbox, outbox.id)
    if row is None:
        return
    row.status = "vectors_ready"
    db.commit()
    try:
        from app.rag.observability.metrics import record_index_outbox

        record_index_outbox("vectors_ready")
    except Exception:  # noqa: BLE001
        pass


def mark_vectors_failed(db: Session, outbox: IndexOutbox | None, error: Exception) -> None:
    if outbox is None:
        return
    row = db.get(IndexOutbox, outbox.id)
    if row is None:
        return
    row.status = "failed"
    row.attempts = (row.attempts or 0) + 1
    row.last_error = str(error)[:2000]
    row.available_at = _now() + timedelta(seconds=min(300, 2 ** min(row.attempts, 8)))
    db.commit()
    try:
        from app.rag.observability.metrics import record_index_outbox

        record_index_outbox("vector_failed")
    except Exception:  # noqa: BLE001
        pass


def mark_index_persisted(db: Session, outbox: IndexOutbox | None) -> None:
    """Mark done in the same transaction as the chunk rows (caller commits)."""
    if outbox is None:
        return
    row = db.get(IndexOutbox, outbox.id)
    if row is None:
        return
    row.status = "done"
    row.last_error = None
    try:
        from app.rag.observability.metrics import record_index_outbox

        record_index_outbox("done")
    except Exception:  # noqa: BLE001
        pass


def _title_for(document: Document) -> str:
    try:
        metadata = json.loads(document.doc_metadata or "{}")
    except Exception:  # noqa: BLE001
        metadata = {}
    if isinstance(metadata, dict):
        return str(metadata.get("document_title") or metadata.get("title") or "").strip()
    return ""


def _contextual_text(title: str, heading: str | None, text: str) -> str:
    heading = str(heading or "").strip()
    prefix = "Document: " + title if title else ""
    if heading and heading.lower() != title.lower():
        prefix = (prefix + "\nSection: " + heading).strip()
    if not prefix:
        return text
    return f"{prefix}\n\n{text}"


def _payload(chunk: DocumentChunk, document: Document) -> dict[str, Any]:
    return {
        "chunk_id": str(chunk.id),
        "document_id": str(chunk.document_id),
        "organization_id": str(chunk.organization_id),
        "index": chunk.chunk_index,
        "text": chunk.text,
        "metadata": {},
        "section_heading": chunk.section_heading,
        "parent_chunk_id": str(chunk.parent_chunk_id) if chunk.parent_chunk_id else None,
        "content_hash": chunk.content_hash,
        "token_count": chunk.token_count,
        "strategy": chunk.chunk_strategy,
        "document_version": chunk.document_version,
        "access_scope": chunk.access_scope,
        "source_id": str(document.source_id) if document.source_id else None,
    }


def _reembed_missing(
    db: Session,
    document: Document,
    chunks: list[DocumentChunk],
    point_ids: set[str],
    index: Any,
) -> int:
    by_id = {str(chunk.id): chunk for chunk in chunks}
    selected = [by_id[pid] for pid in point_ids if pid in by_id]
    if not selected:
        return 0
    title = _title_for(document)
    texts = [_contextual_text(title, chunk.section_heading, chunk.text) for chunk in selected]
    config = RagConfig.from_settings()
    embedder = RagEmbeddingProvider(config)
    vectors = embedder.embed_documents(texts)
    if len(vectors) != len(selected):
        raise RuntimeError(
            f"re-embedding returned {len(vectors)} vectors for {len(selected)} chunks"
        )
    index.upsert_chunks([_payload(chunk, document) for chunk in selected], vectors)
    return len(selected)


def _reconcile_row(db: Session, outbox: IndexOutbox, index: Any, max_attempts: int) -> str:
    document = db.get(Document, outbox.document_id)
    if document is None:
        db.delete(outbox)
        db.commit()
        return "completed"
    if document.status in (DocumentStatus.pending, DocumentStatus.processing):
        # An active ingestion owns this document; do not race it with recovery.
        return "skipped"

    chunks = (
        db.query(DocumentChunk)
        .filter(
            DocumentChunk.document_id == document.id,
            DocumentChunk.indexed_at.isnot(None),
        )
        .order_by(DocumentChunk.chunk_index.asc())
        .all()
    )
    expected = {str(chunk.id) for chunk in chunks}
    existing = index.existing_point_ids(str(document.organization_id), str(document.id))

    if not expected:
        # The chunk transaction never committed. Any vectors are orphans.
        if existing:
            index.delete_points(sorted(existing))
        outbox.status = "done" if document.status == DocumentStatus.failed else "failed"
        outbox.last_error = None if outbox.status == "done" else "no persisted chunk rows"
        db.commit()
        return "cleaned" if existing else "completed"

    orphans = existing - expected
    if orphans:
        index.delete_points(sorted(orphans))
    missing = expected - existing
    reindexed = 0
    if missing:
        reindexed = _reembed_missing(db, document, chunks, missing, index)
        existing = index.existing_point_ids(str(document.organization_id), str(document.id))
        still_missing = expected - existing
        if still_missing:
            raise RuntimeError(
                f"{len(still_missing)} point(s) still missing after re-embedding"
            )
    outbox.status = "done"
    outbox.last_error = None
    db.commit()
    return "reindexed" if reindexed else "verified"


def reconcile_index(
    db: Session,
    limit: int | None = None,
    grace_seconds: int | None = None,
    document_id: uuid.UUID | None = None,
    index: Any | None = None,
) -> dict[str, int]:
    """Retry pending index work, verify points and remove stale vectors."""
    if not settings.index_outbox_enabled:
        return {"checked": 0}
    limit = int(limit or settings.index_reconcile_batch_size)
    grace = 60 if grace_seconds is None else int(grace_seconds)
    max_attempts = int(settings.index_outbox_max_attempts)
    now = _now()
    # "failed" rows remain recoverable until attempts are exhausted, then they
    # become operator-visible and stop consuming every batch.
    query = db.query(IndexOutbox).filter(
        or_(
            IndexOutbox.status.in_(("pending", "vectors_ready")),
            and_(IndexOutbox.status == "failed", IndexOutbox.attempts < max_attempts),
        ),
        IndexOutbox.available_at <= now,
    )
    if grace > 0:
        query = query.filter(IndexOutbox.created_at <= now - timedelta(seconds=grace))
    if document_id is not None:
        query = query.filter(IndexOutbox.document_id == document_id)
    rows = query.order_by(IndexOutbox.available_at.asc()).limit(limit).all()

    vector_index = index or get_vector_index()
    stats = {"checked": 0, "completed": 0, "reindexed": 0, "cleaned": 0, "retried": 0, "skipped": 0}
    for outbox in rows:
        stats["checked"] += 1
        try:
            outcome = _reconcile_row(db, outbox, vector_index, max_attempts)
        except Exception as exc:  # noqa: BLE001 - one bad document must not stop the batch
            db.rollback()
            row = db.get(IndexOutbox, outbox.id)
            if row is None:
                continue
            row.attempts = (row.attempts or 0) + 1
            row.last_error = str(exc)[:2000]
            row.available_at = _now() + timedelta(seconds=min(300, 2 ** min(row.attempts, 8)))
            if row.attempts >= max_attempts:
                row.status = "failed"
            db.commit()
            stats["retried"] += 1
            logger.warning("index reconciliation failed for document %s: %s", outbox.document_id, exc)
            continue
        if outcome == "skipped":
            stats["skipped"] += 1
        elif outcome == "completed":
            stats["completed"] += 1
        elif outcome == "cleaned":
            stats["completed"] += 1
            stats["cleaned"] += 1
        elif outcome == "reindexed":
            stats["completed"] += 1
            stats["reindexed"] += 1
        else:
            stats["completed"] += 1
    return stats
