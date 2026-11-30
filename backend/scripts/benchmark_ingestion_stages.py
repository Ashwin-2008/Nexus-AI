"""Stage-level ingestion benchmark (synthetic or staging).

Measures the real pipeline stages - load, validate, parse, chunk, embed, vector
index, PostgreSQL persist - plus scheduler queue wait and end-to-end latency at
concurrency 1, 2, 4 and 8. It uses whatever services the environment points at:

    # local synthetic (SQLite + memory index + hashing embeddings)
    python scripts/benchmark_ingestion_stages.py --items 8

    # staging (PostgreSQL + Qdrant + real embedding provider)
    DATABASE_URL=postgresql+psycopg://... VECTOR_INDEX_BACKEND=qdrant \
    QDRANT_URL=... EMBEDDING_PROVIDER=openai_compatible ... \
    python scripts/benchmark_ingestion_stages.py --items 32

Output is JSON. Never treat local SQLite/memory numbers as production evidence;
the report labels the database, vector backend and embedding provider actually
used so synthetic and real-provider runs cannot be confused.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
BENCH_DIR = BACKEND / ".bench"
BENCH_DIR.mkdir(exist_ok=True)
STAGE_DB = BENCH_DIR / f"stages-{uuid.uuid4().hex[:8]}.sqlite3"

os.environ.setdefault("SECRET_KEY", "benchmark-only-secret-key-1234567890")
os.environ.setdefault("DATABASE_URL", f"sqlite+pysqlite:///{STAGE_DB.as_posix()}")
os.environ.setdefault("REDIS_URL", "")
os.environ.setdefault("INGESTION_USE_CELERY", "false")
os.environ.setdefault("STORAGE_BACKEND", "local")
os.environ.setdefault("STORAGE_ROOT", (BENCH_DIR / "storage").as_posix())
os.environ.setdefault("RATE_LIMIT_ENABLED", "false")
os.environ.setdefault("VECTOR_INDEX_BACKEND", "memory")
os.environ.setdefault("EMBEDDING_PROVIDER", "hashing")
os.environ.setdefault("EMBEDDING_CACHE_BACKEND", "memory")
os.environ.setdefault("ENVIRONMENT", "development")

sys.path.insert(0, str(BACKEND))

from app.core.config import settings  # noqa: E402
from app.db import session as db_session_module  # noqa: E402
from app.db.base import Base  # noqa: E402
from app.models.document import Document, DocumentStatus  # noqa: E402
from app.models.user import Organization, Role, User  # noqa: E402
from app.rag.ingestion.pipeline import IngestionPipeline  # noqa: E402
from app.services.ingestion_service import secure_store  # noqa: E402

STAGES = ("load_ms", "validate_ms", "parse_ms", "chunk_ms", "embed_ms", "index_ms", "persist_ms", "total_ms")


def _prepare_org() -> tuple[uuid.UUID, uuid.UUID]:
    Base.metadata.create_all(bind=db_session_module.engine)
    db = db_session_module.SessionLocal()
    try:
        suffix = uuid.uuid4().hex[:10]
        role = Role(name=f"stage-{suffix}", description="benchmark")
        org = Organization(name="Stage Benchmark Org")
        db.add_all([role, org])
        db.flush()
        user = User(
            email=f"stage-{suffix}@example.invalid",
            hashed_password="x",
            organization_id=org.id,
            role_id=role.id,
        )
        db.add(user)
        db.commit()
        return org.id, user.id
    finally:
        db.close()


def _prepare_documents(org_id: uuid.UUID, user_id: uuid.UUID, count: int) -> list[uuid.UUID]:
    db = db_session_module.SessionLocal()
    ids: list[uuid.UUID] = []
    try:
        for index in range(count):
            body = (
                f"Stage benchmark document {index}. "
                "Nexus AI ingests connector content, chunks it, embeds each chunk and "
                "writes both the vector index and PostgreSQL metadata. "
            ) * 40
            data = body.encode("utf-8")
            path, backend = secure_store(
                org_id, f"stage-{uuid.uuid4().hex[:8]}-{index}.txt", data, "text/plain"
            )
            document = Document(
                organization_id=org_id,
                uploaded_by=user_id,
                filename=f"stage-{index}.txt",
                content_type="text/plain",
                file_size=len(data),
                storage_path=path,
                storage_backend=backend,
                status=DocumentStatus.completed,
                version=1,
                access_scope="organization",
            )
            db.add(document)
            db.commit()
            ids.append(document.id)
    finally:
        db.close()
    return ids


def _run_one(document_id: uuid.UUID, submitted_at: float) -> dict[str, float]:
    queue_wait_ms = (time.monotonic() - submitted_at) * 1000
    db = db_session_module.SessionLocal()
    try:
        document = db.get(Document, document_id)
        if document is None:
            raise RuntimeError(f"document {document_id} disappeared")
        outcome = IngestionPipeline().run(db, document)
        db.commit()
        result = {stage: float(outcome.timings.get(stage, 0)) for stage in STAGES}
        result["queue_wait_ms"] = queue_wait_ms
        result["e2e_ms"] = queue_wait_ms + result["total_ms"]
        return result
    finally:
        db.close()


def _measure(org_id: uuid.UUID, user_id: uuid.UUID, items: int, workers: int, reps: int) -> dict:
    samples: list[list[dict[str, float]]] = []
    errors: list[str] = []
    for _ in range(max(1, reps)):
        ids = _prepare_documents(org_id, user_id, items)
        submitted_at = time.monotonic()
        rows: list[dict[str, float]] = []
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(_run_one, document_id, submitted_at)
                for document_id in ids
            ]
            for future in futures:
                try:
                    rows.append(future.result())
                except Exception as exc:  # noqa: BLE001 - one bad document is data
                    errors.append(f"{type(exc).__name__}: {exc}")
        samples.append(rows)

    flat = [row for batch in samples for row in batch]
    summary: dict[str, object] = {
        "workers": workers,
        "items": items,
        "reps": reps,
        "successful": len(flat),
        "errors": len(errors),
    }
    for stage in (*STAGES, "queue_wait_ms", "e2e_ms"):
        values = [row[stage] for row in flat]
        summary[stage] = round(statistics.median(values), 1) if values else None
    if errors:
        summary["error_sample"] = errors[:3]
    return summary


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--items", type=int, default=8)
    parser.add_argument("--reps", type=int, default=1)
    parser.add_argument("--concurrency", default="1,2,4,8")
    args = parser.parse_args()
    workers = [int(value) for value in args.concurrency.split(",") if value.strip()]
    org_id, user_id = _prepare_org()
    report = {
        "measured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "python": sys.version.split()[0],
        "configuration": {
            "database": settings.database_url.split("://", 1)[0],
            "vector_backend": settings.vector_index_backend,
            "embedding_provider": settings.embedding_provider,
            "embedding_model": settings.embedding_model,
            "cache_backend": settings.embedding_cache_backend,
            "source_lock_enabled": settings.source_lock_enabled,
            "index_outbox_enabled": settings.index_outbox_enabled,
            "items_per_run": args.items,
            "reps": args.reps,
        },
        "stages_ms": list(STAGES) + ["queue_wait_ms", "e2e_ms"],
        "concurrency": [
            _measure(org_id, user_id, args.items, worker_count, args.reps)
            for worker_count in workers
        ],
    }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
