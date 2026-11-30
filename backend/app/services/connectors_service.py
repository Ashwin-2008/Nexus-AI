"""Connector sync: fetch external items and ingest them as Documents.

Items are stored through the same storage + ingestion pipeline as uploads
(Supabase/MinIO/local → extraction → chunking → embeddings → Qdrant), so connector
content lands in the same knowledge base, search and RAG paths.

Deduplication: documents are keyed by org + deterministic filename
"<type>/<external_id>.txt"; unchanged content (sha256) is skipped.

Robustness notes:
- Counters are committed incrementally, because a failed ingestion can trigger a
  session rollback that would otherwise erase the counters for earlier items.
- A sync can run in a Celery worker or in an in-process background task. Both
  paths go through the same code and persist terminal failures.
"""
from __future__ import annotations

import json
import logging
import re
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.connector import ConnectorSyncJob, DataSource
from app.models.document import Document, DocumentChunk, DocumentStatus
from app.rag.observability.metrics import record_source_lock
from app.services.coordination import acquire_source_lock
from app.services.connectors import (
    ConnectorContext,
    ConnectorError,
    ConnectorItem,
    classify_connector_error,
    get_connector,
    parse_config,
)
from app.services.credentials import decrypt_credentials
from app.services.ingestion_service import (
    create_ingestion_job,
    load_document_bytes,
    process_document_job,
    secure_store,
)

logger = logging.getLogger(__name__)

# Bounded per-source defaults (env-overridable via config fields on the source)
DEFAULT_MAX_ITEMS = 200
DEFAULT_STALE_MINUTES = 60


def _slug(value: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", value).strip("._")
    return (slug or "item")[:180]


_MIME_EXTENSIONS = {
    "text/html": ".html",
    "application/xhtml+xml": ".html",
    "application/json": ".json",
    "text/markdown": ".md",
    "text/csv": ".csv",
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "text/plain": ".txt",
}


def _item_extension(item: ConnectorItem) -> str:
    extension = _MIME_EXTENSIONS.get((item.mime or "").split(";")[0].strip().lower())
    if extension:
        return extension
    suffix = Path(item.uri or "").suffix.lower()
    return suffix if suffix in {".md", ".html", ".htm", ".json", ".csv", ".txt"} else ".txt"


def build_connector_filename(source_type: str, external_id: str, extension: str = ".txt") -> str:
    return f"connector/{source_type}/{_slug(external_id)}{extension}"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _error_summary(errors: list[str], limit: int = 2000) -> str | None:
    if not errors:
        return None
    return "\n".join(errors)[:limit]


def _fail_sync(db: Session, job_id: uuid.UUID, source_id: uuid.UUID, message: str) -> dict[str, Any]:
    """Persist a terminal failure without letting a broken session mask it."""
    message = (message or "sync failed")[:2000]
    try:
        db.rollback()
        job = db.get(ConnectorSyncJob, job_id)
        source = db.get(DataSource, source_id)
        now = _utcnow()
        if job is not None:
            job.status = "failed"
            job.error = message
            job.finished_at = now
        if source is not None:
            source.status = "error"
            source.last_sync_status = "failed"
            source.last_error = message[:500]
        db.commit()
    except Exception:  # noqa: BLE001 — a DB outage must not hide the original error
        db.rollback()
        logger.exception("could not persist connector sync failure")
    return {"status": "failed", "error": message[:500]}


def _same_content(existing: Document, digest: str) -> bool:
    """True only when the stored row indexed exactly these bytes."""
    if (existing.content_hash or "") == digest:
        return True
    try:
        metadata = json.loads(existing.doc_metadata or "{}")
    except Exception:  # noqa: BLE001 - legacy rows may hold non-JSON text
        return False
    return isinstance(metadata, dict) and metadata.get("content_hash") == digest


def _increment(db: Session, job_id: uuid.UUID, field: str) -> None:
    """Atomically bump one counter (worker threads own other sessions)."""
    column = getattr(ConnectorSyncJob, field)
    db.query(ConnectorSyncJob).filter(ConnectorSyncJob.id == job_id).update(
        {column: column + 1}, synchronize_session=False
    )
    db.commit()


_CHECKPOINT_MAX_BYTES = 256 * 1024


def _load_checkpoint(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except Exception:  # noqa: BLE001 - a corrupt checkpoint must not block sync
        logger.warning("ignoring corrupt connector checkpoint")
        return {}
    return value if isinstance(value, dict) else {}


def _checkpoint_json(checkpoint: dict[str, Any] | None) -> str | None:
    if not checkpoint:
        return None
    encoded = json.dumps(checkpoint, ensure_ascii=False, sort_keys=True)
    if len(encoded.encode("utf-8")) > _CHECKPOINT_MAX_BYTES:
        logger.warning("connector checkpoint exceeds %s bytes; not persisting", _CHECKPOINT_MAX_BYTES)
        return None
    return encoded


def _save_checkpoint(
    db: Session,
    source_id: uuid.UUID,
    job_id: uuid.UUID,
    owner_token: str,
    checkpoint: dict[str, Any] | None,
    synced_at: datetime | None,
) -> bool:
    """Advance the source checkpoint only if this job still owns the source.

    The ownership test lives in the UPDATE itself, so a worker whose lock
    expired (and whose source was taken over) cannot overwrite newer progress.
    """
    owner_ok = (
        db.query(ConnectorSyncJob.id)
        .filter(
            ConnectorSyncJob.id == job_id,
            ConnectorSyncJob.owner_token == owner_token,
            ConnectorSyncJob.status == "running",
        )
        .exists()
    )
    values: dict[str, Any] = {"sync_checkpoint": _checkpoint_json(checkpoint)}
    if synced_at is not None:
        values["last_synced_at"] = synced_at
    updated = (
        db.query(DataSource)
        .filter(DataSource.id == source_id, owner_ok)
        .update(values, synchronize_session=False)
    )
    db.commit()
    return bool(updated)


def _connector_document(
    db: Session, organization_id: uuid.UUID, source_id: uuid.UUID, source_type: str, external_id: str
) -> Document | None:
    extensions = {".txt", *_MIME_EXTENSIONS.values()}
    filenames = [build_connector_filename(source_type, external_id, ext) for ext in sorted(extensions)]
    doc = (
        db.query(Document)
        .filter(
            Document.organization_id == organization_id,
            Document.source_id == source_id,
            Document.filename.in_(filenames),
        )
        .first()
    )
    if doc is not None:
        return doc
    # Legacy rows may have been stored with a different extension.
    for candidate in (
        db.query(Document)
        .filter(Document.organization_id == organization_id, Document.source_id == source_id)
        .limit(500)
        .all()
    ):
        try:
            metadata = json.loads(candidate.doc_metadata or "{}")
        except Exception:  # noqa: BLE001
            continue
        if isinstance(metadata, dict) and metadata.get("external_id") == external_id:
            return candidate
    return None


def _delete_source_document(
    db: Session,
    organization_id: uuid.UUID,
    source_id: uuid.UUID,
    source_type: str,
    external_id: str,
) -> bool:
    """Remove one document, its chunk rows and its vectors (idempotent).

    Vector deletion happens before the database delete and is not swallowed: if
    Qdrant is unavailable, keeping the document (and retrying on the next sync)
    is safer than deleting the source of truth and leaving searchable orphans.
    """
    doc = _connector_document(db, organization_id, source_id, source_type, external_id)
    if doc is None:
        return False
    from app.services.vector_index import get_vector_index

    get_vector_index().delete_document(str(organization_id), str(doc.id))
    db.query(DocumentChunk).filter(DocumentChunk.document_id == doc.id).delete(synchronize_session=False)
    db.delete(doc)
    db.commit()
    return True


def _reconcile_missing_documents(
    db: Session,
    organization_id: uuid.UUID,
    source_id: uuid.UUID,
    source_type: str,
    keep_external_ids: set[str],
) -> int:
    """Delete documents absent from an authoritative full listing."""
    removed = 0
    rows = (
        db.query(Document)
        .filter(Document.organization_id == organization_id, Document.source_id == source_id)
        .yield_per(100)
    )
    for doc in rows:
        try:
            metadata = json.loads(doc.doc_metadata or "{}")
        except Exception:  # noqa: BLE001
            continue
        external_id = str(metadata.get("external_id") or "") if isinstance(metadata, dict) else ""
        if not external_id or external_id in keep_external_ids:
            continue
        if _delete_source_document(db, organization_id, source_id, source_type, external_id):
            removed += 1
    return removed


def _fail_job_locked(db: Session, job_id: uuid.UUID, source_id: uuid.UUID) -> dict[str, Any]:
    """Another worker owns this source: fail this job without flagging the source."""
    message = "Another sync is already running for this data source [LOCK_HELD]"
    try:
        db.rollback()
        job = db.get(ConnectorSyncJob, job_id)
        if job is not None:
            job.status = "failed"
            job.error = message
            job.finished_at = _utcnow()
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception("could not persist lock-conflict failure")
    return {"status": "failed", "error": message}


def _effective_concurrency(db: Session) -> int:
    configured = max(1, min(16, int(getattr(settings, "connector_ingest_concurrency", 1) or 1)))
    try:
        dialect = db.get_bind().dialect.name
    except Exception:  # noqa: BLE001 - fall back to safe serial execution
        dialect = ""
    # SQLite has a single writer; parallel sessions would fail with
    # "database is locked" instead of going faster.
    return 1 if dialect == "sqlite" else configured


def _item_error_text(external_id: str, exc: BaseException) -> str:
    return (
        f"{external_id}: [{classify_connector_error(exc)}] "
        f"{type(exc).__name__}: {exc}"
    )


def _prepare_item(
    db: Session,
    job_id: uuid.UUID,
    organization_id: uuid.UUID,
    created_by: uuid.UUID | None,
    source_id: uuid.UUID,
    source_type: str,
    item: ConnectorItem,
) -> tuple[uuid.UUID, uuid.UUID, str] | None:
    """Persist one fetched item and its queued ingestion job.

    Scalar source fields are passed in rather than the ORM instance, so commits
    inside the loop cannot expire it and trigger a reload per item.

    Returns (document_id, ingestion_job_id, external_id) for the worker pool,
    or None when the item is an unchanged duplicate (counted as skipped).
    """
    content = item.data if item.data is not None else (item.text or "").encode("utf-8")
    content_hash = item.content_hash()
    extension = _item_extension(item)
    filename = build_connector_filename(source_type, item.external_id, extension)
    content_type = item.mime or "text/plain"

    existing = (
        db.query(Document)
        .filter(
            Document.organization_id == organization_id,
            Document.filename == filename,
        )
        .first()
    )
    if (
        existing is not None
        and existing.status == DocumentStatus.completed
        and _same_content(existing, content_hash)
    ):
        # Unchanged content: no storage write, no parse, no embedding call.
        _increment(db, job_id, "skipped")
        return None

    storage_path, storage_backend = secure_store(
        organization_id, filename, content, content_type=content_type
    )
    metadata: dict[str, Any] = {
        "filename": filename,
        "content_type": content_type,
        "size_bytes": len(content),
        "extension": extension,
        "source": "connector",
        "connector_type": source_type,
        "external_id": item.external_id,
        "content_hash": content_hash,
        "uri": item.uri,
        "connector_metadata": item.metadata,
    }
    if existing is not None:
        # Re-ingest in place (same document row, fresh ingestion job)
        existing.status = DocumentStatus.pending
        existing.error_message = None
        existing.content_type = content_type
        existing.file_size = len(content)
        existing.storage_path = storage_path
        existing.storage_backend = storage_backend
        existing.content_hash = content_hash
        existing.source_id = source_id
        existing.access_scope = "organization"
        doc = existing
    else:
        doc = Document(
            organization_id=organization_id,
            uploaded_by=created_by,
            filename=filename,
            content_type=content_type,
            file_size=len(content),
            storage_path=storage_path,
            storage_backend=storage_backend,
            status=DocumentStatus.pending,
            retry_count=0,
            content_hash=content_hash,
            source_id=source_id,
            access_scope="organization",
        )
        db.add(doc)
    doc.doc_metadata = json.dumps(metadata, ensure_ascii=False)
    db.flush()
    ingestion = create_ingestion_job(db, doc, attempt=1)
    # Capture ids before commit: expire_on_commit would otherwise force a
    # reload that can fail for rows touched by concurrent worker sessions.
    document_id, ingestion_id = doc.id, ingestion.id
    db.commit()
    return document_id, ingestion_id, item.external_id


def _run_item_ingestion(
    document_id: uuid.UUID, ingestion_id: uuid.UUID, source_type: str, external_id: str
) -> tuple[bool, str | None]:
    """Run one document pipeline in its own session (thread-safe)."""
    from app.db import session as db_session

    db = db_session.SessionLocal()
    try:
        process_document_job(
            db, document_id, ingestion_id, worker_name=f"connector:{source_type}"
        )
        return True, None
    except Exception as exc:  # noqa: BLE001 - reported to the sync job, not raised
        logger.warning("connector item ingestion failed (%s/%s): %s", source_type, external_id, exc)
        return False, _item_error_text(external_id, exc)
    finally:
        db.close()


def _drain(
    db: Session,
    job_id: uuid.UUID,
    futures: list[Future[tuple[bool, str | None]]],
    errors: list[str],
) -> None:
    for future in futures:
        try:
            ok, error = future.result()
        except Exception as exc:  # noqa: BLE001 - a crashed worker must not break the sync
            ok, error = False, _item_error_text("unknown", exc)
        if ok:
            _increment(db, job_id, "ingested")
        else:
            _increment(db, job_id, "failed")
            if error:
                errors.append(error)

def sync_data_source(
    db: Session,
    source: DataSource,
    job: ConnectorSyncJob,
    owner_token: str | None = None,
    lock: Any | None = None,
) -> dict[str, Any]:
    """Run one sync under an exclusive per-source lock.

    The lock is the cross-process gate: two workers, two API instances or a
    Celery retry must never fetch and checkpoint the same source concurrently.
    """
    source_id, job_id = source.id, job.id
    acquired_here = False
    if lock is None:
        lock = acquire_source_lock(source_id, wait_seconds=0.0)
        acquired_here = True
    if lock is None:
        record_source_lock("conflict")
        return _fail_job_locked(db, job_id, source_id)
    record_source_lock("acquired")
    lock.start_renewal()
    owner_token = owner_token or uuid.uuid4().hex
    try:
        return _sync_under_lock(db, source, job, owner_token, lock)
    finally:
        if acquired_here:
            lock.release()


def _sync_under_lock(
    db: Session, source: DataSource, job: ConnectorSyncJob, owner_token: str, lock: Any
) -> dict[str, Any]:
    source_id, job_id = source.id, job.id
    try:
        connector = get_connector(source.type)
        config = parse_config(source.config)
    except Exception as e:  # noqa: BLE001 — unknown type/bad config is a job failure
        return _fail_sync(db, job_id, source_id, f"Connector setup failed: {e}")

    try:
        credentials = decrypt_credentials(source.credentials_encrypted)
    except Exception as e:  # noqa: BLE001 — surfaced in job, not a 500
        return _fail_sync(db, job_id, source_id, f"Credential decryption failed: {e}")

    # Incremental fetch: connectors that support a watermark (REST since,
    # Google Drive modifiedTime) receive the previous success time. Connectors
    # with finer-grained progress use the durable checkpoint instead.
    last_synced = _as_aware(source.last_synced_at)
    checkpoint = _load_checkpoint(source.sync_checkpoint)
    ctx = ConnectorContext(
        config=config,
        credentials=credentials,
        since_iso=last_synced.isoformat() if last_synced else None,
        checkpoint=checkpoint,
    )
    job = db.get(ConnectorSyncJob, job_id)
    if job is None:
        return {"status": "failed", "error": "Sync job not found"}
    job.status = "running"
    job.owner_token = owner_token
    job.error = None
    db.commit()

    try:
        connector.validate(ctx)
        items = list(connector.fetch(ctx, max_items=int(config.get("max_items", DEFAULT_MAX_ITEMS))))
    except ConnectorError as e:
        return _fail_sync(db, job_id, source_id, str(e))
    except Exception as e:  # noqa: BLE001 — connector crashes are job failures
        logger.exception("connector fetch crashed (%s)", source.type)
        return _fail_sync(db, job_id, source_id, f"Connector fetch crashed: {e}")

    content_items = [item for item in items if not (item.metadata or {}).get("__deleted__")]
    deletion_items = [item for item in items if (item.metadata or {}).get("__deleted__")]

    # Commit fetched early; per-item rollbacks must not erase progress.
    job = db.get(ConnectorSyncJob, job_id)
    job.fetched = len(content_items)
    db.commit()

    errors: list[str] = []
    source_type = source.type
    # Snapshot scalar source fields: later commits expire ORM attributes, and a
    # per-item reload would add a query to every document.
    organization_id = source.organization_id
    created_by = source.created_by
    source_pk = source.id
    workers = _effective_concurrency(db)
    futures: list[Future[tuple[bool, str | None]]] = []
    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for item in content_items:
                try:
                    prepared = _prepare_item(
                        db, job_id, organization_id, created_by, source_pk, source_type, item
                    )
                except Exception as exc:  # noqa: BLE001 — per-item failure must not kill the sync
                    db.rollback()
                    _increment(db, job_id, "failed")
                    errors.append(_item_error_text(item.external_id, exc))
                    logger.warning(
                        "connector item preparation failed (%s/%s): %s",
                        source_type, item.external_id, exc, exc_info=True,
                    )
                    continue
                if prepared is None:
                    continue
                document_id, ingestion_id, external_id = prepared
                futures.append(
                    pool.submit(_run_item_ingestion, document_id, ingestion_id, source_type, external_id)
                )
                # Bound outstanding work: a large source must not queue every
                # document (and its parsed chunks) in memory at once.
                if len(futures) >= workers * 2:
                    _drain(db, job_id, futures, errors)
                    futures.clear()
            _drain(db, job_id, futures, errors)
            futures.clear()
    finally:
        for future in futures:
            future.cancel()

    # Explicit deletion markers (removed pages/files) are applied one by one so
    # the vector store, chunk rows and document row stay consistent.
    deleted = 0
    for item in deletion_items:
        try:
            if _delete_source_document(db, organization_id, source_pk, source_type, item.external_id):
                deleted += 1
        except Exception as exc:  # noqa: BLE001 - one bad deletion must not fail the whole sync
            db.rollback()
            _increment(db, job_id, "failed")
            errors.append(_item_error_text(item.external_id, exc))
            logger.warning("connector item deletion failed (%s/%s): %s", source_type, item.external_id, exc)

    # Counters were incremented by worker threads in their own sessions.
    db.expire_all()
    job = db.get(ConnectorSyncJob, job_id)
    source = db.get(DataSource, source_id)
    if job is None or source is None:
        return {"status": "failed", "error": "Sync job or source disappeared"}

    try:
        checkpoint_hook = getattr(connector, "next_checkpoint", None)
        next_checkpoint = checkpoint_hook(ctx, content_items) if callable(checkpoint_hook) else None
    except Exception:  # noqa: BLE001 - never fail an otherwise good sync over progress bookkeeping
        logger.exception("connector checkpoint computation failed")
        errors.append("checkpoint computation failed")
        next_checkpoint = None
    if not isinstance(next_checkpoint, dict):
        next_checkpoint = None

    if job.failed == 0 and next_checkpoint and next_checkpoint.get("authoritative"):
        # A complete full listing is authoritative: documents that disappeared
        # upstream are removed here. Incremental fetches never take this path.
        keep_ids = {item.external_id for item in content_items}
        try:
            deleted += _reconcile_missing_documents(db, organization_id, source_pk, source_type, keep_ids)
        except Exception:  # noqa: BLE001
            db.rollback()
            _increment(db, job_id, "failed")
            errors.append("authoritative deletion reconciliation failed")
            logger.exception("authoritative reconciliation failed")

    now = _utcnow()
    job.finished_at = now
    if job.failed and not (job.ingested or job.skipped):
        final_status = "failed"
    elif job.failed:
        final_status = "partial"
    else:
        final_status = "succeeded"
    job.error = _error_summary(errors)
    job.deleted = (job.deleted or 0) + deleted

    owns_source = not getattr(lock, "lost", False)
    if final_status == "succeeded" and owns_source:
        # Advance the durable checkpoint only for a fully successful sync, and
        # only while this job still owns the source lock (checked in SQL).
        owns_source = _save_checkpoint(db, source_pk, job_id, owner_token, next_checkpoint, now)
    elif final_status in {"succeeded", "partial"}:
        # Partial syncs keep the old checkpoint so missed work is retried, but
        # still record that a sync attempt reached the source.
        source.last_synced_at = now

    if owns_source:
        source.status = "error" if final_status == "failed" else "active"
        source.last_sync_status = final_status
        source.last_error = _error_summary(errors, 500)
    job.status = final_status
    db.commit()
    return {
        "status": final_status,
        "fetched": job.fetched,
        "ingested": job.ingested,
        "skipped": job.skipped,
        "failed": job.failed,
        "deleted": deleted,
        "error": job.error,
    }


def run_sync_job_by_id(source_id: uuid.UUID, job_id: uuid.UUID) -> None:
    """Run a queued sync job in a fresh session (API background task/worker)."""
    from app.db import session as db_session

    db = db_session.SessionLocal()
    try:
        # Claim the job atomically: a Celery worker and the API fallback must
        # not run the same sync twice when both are available. The owner token
        # is written in the same UPDATE and gates checkpoint persistence.
        owner_token = uuid.uuid4().hex
        claimed = (
            db.query(ConnectorSyncJob)
            .filter(
                ConnectorSyncJob.id == job_id,
                ConnectorSyncJob.status == "queued",
            )
            .update({"status": "running", "owner_token": owner_token}, synchronize_session=False)
        )
        db.commit()
        if not claimed:
            return
        source = db.get(DataSource, source_id)
        job = db.get(ConnectorSyncJob, job_id)
        if source is None or job is None:
            return
        sync_data_source(db, source, job, owner_token=owner_token)
    except Exception as e:  # noqa: BLE001 — last-resort guard so jobs never stay running
        logger.exception("connector sync crashed")
        _fail_sync(db, job_id, source_id, f"Sync crashed: {e}")
    finally:
        db.close()


def active_sync_job(
    db: Session, source_id: uuid.UUID, stale_minutes: int | None = None
) -> ConnectorSyncJob | None:
    """Return a recent queued/running job, or None when it should be superseded."""
    running_limit = int(
        stale_minutes or getattr(settings, "connector_sync_stale_minutes", DEFAULT_STALE_MINUTES)
    )
    queued_limit = int(
        getattr(settings, "connector_sync_queued_stale_minutes", 5) or 5
    )
    rows = (
        db.query(ConnectorSyncJob)
        .filter(
            ConnectorSyncJob.data_source_id == source_id,
            ConnectorSyncJob.status.in_(["queued", "running"]),
        )
        .order_by(ConnectorSyncJob.started_at.desc())
        .limit(5)
        .all()
    )
    now = _utcnow()
    for job in rows:
        started = _as_aware(job.started_at)
        if started is None:
            continue
        limit = queued_limit if job.status == "queued" else running_limit
        if (now - started) < timedelta(minutes=limit):
            return job
    return None


def reap_stale_sync_jobs(db: Session, source: DataSource) -> int:
    """Mark abandoned queued/running jobs as failed so the UI is never stuck."""
    running_limit = int(
        getattr(settings, "connector_sync_stale_minutes", DEFAULT_STALE_MINUTES)
    )
    queued_limit = int(
        getattr(settings, "connector_sync_queued_stale_minutes", 5) or 5
    )
    rows = (
        db.query(ConnectorSyncJob)
        .filter(
            ConnectorSyncJob.data_source_id == source.id,
            ConnectorSyncJob.status.in_(["queued", "running"]),
        )
        .all()
    )
    now = _utcnow()
    expired = 0
    for job in rows:
        started = _as_aware(job.started_at)
        limit = queued_limit if job.status == "queued" else running_limit
        if started is not None and (now - started) < timedelta(minutes=limit):
            continue
        job.status = "failed"
        job.error = (
            f"Sync did not start or finish within {limit} minutes. "
            "The background worker may be missing; trigger the sync again."
        )
        job.finished_at = now
        expired += 1
    if expired:
        if source.status != "disabled":
            source.status = "error"
        source.last_sync_status = "failed"
        source.last_error = f"{expired} sync job(s) timed out"
        db.commit()
    return expired


def run_sync_by_id(db: Session, source_id: uuid.UUID) -> dict[str, Any]:
    """Run a sync for a data source by id (used by scripts/tests)."""
    source = db.get(DataSource, source_id)
    if source is None:
        return {"status": "failed", "error": f"Data source {source_id} not found"}
    job = ConnectorSyncJob(
        data_source_id=source.id,
        organization_id=source.organization_id,
        status="queued",
    )
    db.add(job)
    db.commit()
    return sync_data_source(db, source, job)


def document_bytes_for(doc: Document) -> bytes:
    return load_document_bytes(doc.storage_path, doc.storage_backend)
