"""Reproducible scheduler micro-benchmark for connector ingestion.

Run from ``backend``:

    python scripts/benchmark_ingestion.py

Scope: this measures the *orchestration* layer only (item preparation, job
bookkeeping, worker dispatch). The per-document pipeline is replaced by a
fixed 50 ms stub, storage is a no-op and the database is a local SQLite file.
It does not measure network fetch, parsing, embedding-provider latency or
Qdrant writes - run the real pipeline against staging for end-to-end numbers.
"""
from __future__ import annotations

import json
import os
import statistics
import sys
import time
import uuid
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
BENCH_DIR = BACKEND / ".bench"
BENCH_DIR.mkdir(exist_ok=True)

os.environ.setdefault("SECRET_KEY", "benchmark-only-secret-key-1234567890")
# Unique file per run: a previous revision's schema must never be reused.
BENCH_DB = BENCH_DIR / f"bench-{uuid.uuid4().hex[:8]}.sqlite3"
os.environ["DATABASE_URL"] = f"sqlite+pysqlite:///{BENCH_DB.as_posix()}"
os.environ["INGESTION_USE_CELERY"] = "false"
os.environ["STORAGE_BACKEND"] = "local"
os.environ["RATE_LIMIT_ENABLED"] = "false"
os.environ["VECTOR_INDEX_BACKEND"] = "memory"
os.environ["EMBEDDING_PROVIDER"] = "hashing"
os.environ["ENVIRONMENT"] = "development"
# Offline, reproducible: never probe a developer's local Redis during a run.
os.environ["REDIS_URL"] = ""
os.environ["EMBEDDING_CACHE_BACKEND"] = "memory"

sys.path.insert(0, str(BACKEND))

from app.db import session as db_session_module  # noqa: E402
from app.db.base import Base  # noqa: E402
from app.models.connector import ConnectorSyncJob, DataSource  # noqa: E402
from app.models.user import Organization, Role, User  # noqa: E402
from app.rag.embeddings import embed_batched  # noqa: E402
from app.services import connectors_service  # noqa: E402
from app.services.connectors import ConnectorContext, ConnectorItem  # noqa: E402

ITEM_LATENCY = 0.05


class StubConnector:
    """Connector returning a fixed number of synthetic items."""

    type_name = "website"

    def __init__(self, count: int, run_id: str) -> None:
        self.count = count
        self.run_id = run_id

    def validate(self, ctx: ConnectorContext) -> None:
        return None

    def fetch(self, ctx: ConnectorContext, max_items: int = 200):
        for index in range(self.count):
            yield ConnectorItem(
                external_id=f"{self.run_id}-{index}",
                title=f"Item {index}",
                text=f"Benchmark item {index} for {self.run_id}.",
            )


def prepare_database() -> tuple[uuid.UUID, uuid.UUID]:
    engine = db_session_module.engine
    Base.metadata.create_all(bind=engine)
    db = db_session_module.SessionLocal()
    try:
        suffix = uuid.uuid4().hex[:10]
        role = Role(name=f"bench-{suffix}", description="benchmark")
        org = Organization(name="Benchmark Org")
        db.add_all([role, org])
        db.flush()
        user = User(
            email=f"bench-{suffix}@example.invalid",
            hashed_password="x",
            organization_id=org.id,
            role_id=role.id,
        )
        db.add(user)
        db.commit()
        return org.id, user.id
    finally:
        db.close()


def run_sync(org_id: uuid.UUID, user_id: uuid.UUID, count: int, workers: int) -> float:
    db = db_session_module.SessionLocal()
    try:
        source = DataSource(
            organization_id=org_id,
            created_by=user_id,
            name=f"bench-{workers}-{uuid.uuid4().hex[:6]}",
            type="website",
            status="active",
            config=json.dumps({"base_url": "http://benchmark.invalid/"}),
        )
        db.add(source)
        db.commit()
        job = ConnectorSyncJob(
            data_source_id=source.id,
            organization_id=org_id,
            status="queued",
        )
        db.add(job)
        db.commit()

        run_id = uuid.uuid4().hex[:8]
        stub = StubConnector(count, run_id)

        def fake_worker(document_id, ingestion_id, source_type, external_id):
            time.sleep(ITEM_LATENCY)
            return True, None

        original = (
            connectors_service.get_connector,
            connectors_service.secure_store,
            connectors_service._run_item_ingestion,
            connectors_service._effective_concurrency,
        )
        connectors_service.get_connector = lambda _type: stub
        connectors_service.secure_store = lambda *a, **kw: (f"stub://{uuid.uuid4()}", "local")
        connectors_service._run_item_ingestion = fake_worker
        connectors_service._effective_concurrency = lambda _db: workers
        try:
            started = time.monotonic()
            result = connectors_service.sync_data_source(db, source, job)
            elapsed = time.monotonic() - started
        finally:
            (
                connectors_service.get_connector,
                connectors_service.secure_store,
                connectors_service._run_item_ingestion,
                connectors_service._effective_concurrency,
            ) = original
        if result["ingested"] != count:
            raise SystemExit(f"benchmark sanity check failed: {result}")
        return elapsed
    finally:
        db.close()


def scheduler_benchmark(org_id, user_id, count: int = 16, reps: int = 3) -> dict:
    results: dict[str, dict] = {}
    for workers in (1, 2, 4, 8):
        samples = [run_sync(org_id, user_id, count, workers) for _ in range(reps)]
        results[f"workers_{workers}"] = {
            "median_seconds": round(statistics.median(samples), 3),
            "samples": [round(value, 3) for value in samples],
        }
    baseline = results["workers_1"]["median_seconds"]
    for key, value in results.items():
        value["speedup_vs_serial"] = round(baseline / value["median_seconds"], 2)
    return results


def embedding_benchmark(texts: int = 16, batch_size: int = 4, delay: float = 0.02) -> dict:
    """Synthetic provider: isolates batch scheduling, not provider speed."""

    class DelayedProvider:
        name = "synthetic"
        model = "synthetic"
        dimensions = 4

        def embed(self, batch):
            time.sleep(delay)
            return [[0.1, 0.2, 0.3, 0.4] for _ in batch]

    payload = [f"chunk-{index}" for index in range(texts)]
    results = {}
    for workers in (1, 2, 4, 8):
        samples = []
        for _ in range(3):
            started = time.monotonic()
            vectors = embed_batched(
                DelayedProvider(), payload, batch_size=batch_size, max_workers=workers
            )
            samples.append(time.monotonic() - started)
            if len(vectors) != texts:
                raise SystemExit("embedding benchmark produced wrong vector count")
        results[f"workers_{workers}"] = {
            "median_seconds": round(statistics.median(samples), 3),
            "samples": [round(value, 3) for value in samples],
        }
    baseline = results["workers_1"]["median_seconds"]
    for value in results.values():
        value["speedup_vs_serial"] = round(baseline / value["median_seconds"], 2)
    return results


def main() -> None:
    org_id, user_id = prepare_database()
    report = {
        "measured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "python": sys.version.split()[0],
        "scenario": {
            "scheduler_items": 16,
            "per_item_pipeline_seconds": ITEM_LATENCY,
            "storage": "no-op",
            "database": "sqlite (local file)",
            "note": "orchestration overhead only; pipeline replaced by a fixed sleep",
        },
        "scheduler": scheduler_benchmark(org_id, user_id),
        "embedding_batches": embedding_benchmark(),
    }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
