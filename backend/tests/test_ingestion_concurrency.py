"""Concurrency, caching and batching behaviour for connector ingestion.

These tests avoid ``tmp_path`` (the Windows sandbox denies pytest temp roots)
by patching storage and the document pipeline instead of writing files.
"""
from __future__ import annotations

import time
import uuid
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.models.connector import ConnectorSyncJob, DataSource
from app.models.document import Document, DocumentStatus
from app.rag.embeddings import batcher as batcher_module
from app.rag.embeddings.batcher import embed_batched
from app.rag.embeddings.cache import clear_shared_caches, get_shared_cache
from app.services import connectors_service
from app.services.connectors import ConnectorContext, ConnectorItem
from tests.test_authz_boundaries import auth_headers, login_token, register_user
from tests.test_connectors import _wait_for, site_server  # noqa: F401 - pytest fixtures


class _FakeConnector:
    type_name = "website"

    def __init__(self, count: int = 8) -> None:
        self.count = count

    def validate(self, ctx: ConnectorContext) -> None:
        return None

    def fetch(self, ctx: ConnectorContext, max_items: int = 200):
        for index in range(self.count):
            yield ConnectorItem(
                external_id=f"item-{index}",
                title=f"Item {index}",
                text=f"Content for item {index} with enough words to chunk.",
            )


def _make_source(client, email: str, org: str, count: int = 8) -> DataSource:
    from app.db import session as db_session_module

    register_user(client, email, org)
    token = login_token(client, email)
    created = client.post(
        "/api/v1/sources",
        json={"name": "Stub", "type": "website", "config": {"base_url": "http://stub.invalid/"}},
        headers=auth_headers(token),
    )
    assert created.status_code == 201, created.text
    db = db_session_module.SessionLocal()
    try:
        return db.get(DataSource, uuid.UUID(created.json()["id"]))
    finally:
        db.close()


def _run_sync(monkeypatch, db_session, source: DataSource, connector) -> dict:
    job = ConnectorSyncJob(
        data_source_id=source.id,
        organization_id=source.organization_id,
        status="queued",
    )
    db_session.add(job)
    db_session.commit()
    monkeypatch.setattr(connectors_service, "get_connector", lambda _type: connector)
    monkeypatch.setattr(
        connectors_service,
        "secure_store",
        lambda org_id, filename, data, content_type=None: (f"stub://{filename}", "local"),
    )
    return connectors_service.sync_data_source(db_session, source, job)


class TestConnectorIngestionConcurrency:
    def test_items_are_ingested_concurrently_within_bound(self, client, db_session, monkeypatch):
        source = _make_source(client, "conc-a@example.com", "ConcOrgA")
        seen: list[float] = []

        def fake_worker(document_id, ingestion_id, source_type, external_id):
            # Stand-in for parse+embed+index; records overlap between workers.
            seen.append(time.monotonic())
            time.sleep(0.05)
            return True, None

        monkeypatch.setattr(connectors_service, "_effective_concurrency", lambda _db: 4)
        monkeypatch.setattr(connectors_service, "_run_item_ingestion", fake_worker)

        started = time.monotonic()
        result = _run_sync(monkeypatch, db_session, source, _FakeConnector(8))
        elapsed = time.monotonic() - started

        assert result["status"] == "succeeded"
        assert result["fetched"] == 8
        assert result["ingested"] == 8
        assert result["failed"] == 0
        # 8 x 50ms serially is >= 400ms; four workers finish far sooner.
        assert elapsed < 0.30, f"ingestion was not parallel ({elapsed:.3f}s)"
        assert len(seen) == 8

        docs = db_session.query(Document).filter(Document.source_id == source.id).all()
        assert len(docs) == 8

    def test_failed_item_is_counted_and_does_not_stop_the_sync(self, client, db_session, monkeypatch):
        source = _make_source(client, "conc-b@example.com", "ConcOrgB")

        def flaky(document_id, ingestion_id, source_type, external_id):
            if external_id == "item-3":
                return False, f"{external_id}: [PROVIDER_UNAVAILABLE] RuntimeError: boom"
            return True, None

        monkeypatch.setattr(connectors_service, "_effective_concurrency", lambda _db: 2)
        monkeypatch.setattr(connectors_service, "_run_item_ingestion", flaky)

        result = _run_sync(monkeypatch, db_session, source, _FakeConnector(4))
        assert result["status"] == "partial"
        assert result["ingested"] == 3
        assert result["failed"] == 1
        assert "PROVIDER_UNAVAILABLE" in (result["error"] or "")

    def test_unchanged_documents_are_skipped_without_ingestion(self, client, db_session, monkeypatch):
        source = _make_source(client, "conc-c@example.com", "ConcOrgC")
        calls: list[str] = []

        def fake_worker(document_id, ingestion_id, source_type, external_id):
            calls.append(external_id)
            return True, None

        monkeypatch.setattr(connectors_service, "_effective_concurrency", lambda _db: 2)
        monkeypatch.setattr(connectors_service, "_run_item_ingestion", fake_worker)

        first = _run_sync(monkeypatch, db_session, source, _FakeConnector(3))
        assert first["ingested"] == 3
        for doc in db_session.query(Document).filter(Document.source_id == source.id):
            doc.status = DocumentStatus.completed
        db_session.commit()

        calls.clear()
        second = _run_sync(monkeypatch, db_session, source, _FakeConnector(3))
        assert second["fetched"] == 3
        assert second["skipped"] == 3
        assert second["ingested"] == 0
        assert calls == []

    def test_sqlite_is_forced_to_serial(self, db_session):
        assert connectors_service._effective_concurrency(db_session) == 1

    def test_website_sync_end_to_end(self, client, site_server):
        """Real pipeline (storage -> parse -> chunk -> embed -> index) via the API.

        Deliberately avoids ``tmp_path``: pytest temp roots are denied in this
        sandbox, while the default storage root is a normal workspace path.
        """
        register_user(client, "sync-e2e@example.com", "SyncE2E")
        token = login_token(client, "sync-e2e@example.com")
        src = client.post(
            "/api/v1/sources",
            json={
                "name": "Site",
                "type": "website",
                "config": {"base_url": f"{site_server}/", "max_pages": 5},
            },
            headers=auth_headers(token),
        ).json()
        started = client.post(f"/api/v1/sources/{src['id']}/sync", headers=auth_headers(token))
        assert started.status_code == 202, started.text
        job_id = started.json()["id"]

        def sync_done():
            jobs = client.get(f"/api/v1/sources/{src['id']}/syncs", headers=auth_headers(token)).json()
            match = [job for job in jobs if job["id"] == job_id]
            return bool(match) and match[0]["status"] in ("succeeded", "failed")

        assert _wait_for(sync_done), "sync did not finish in time"
        jobs = client.get(f"/api/v1/sources/{src['id']}/syncs", headers=auth_headers(token)).json()
        job = next(entry for entry in jobs if entry["id"] == job_id)
        assert job["status"] == "succeeded", job
        assert job["fetched"] == 2
        assert job["ingested"] == 2
        assert job["failed"] == 0

        docs = [
            doc
            for doc in client.get("/api/v1/documents", headers=auth_headers(token)).json()["items"]
            if doc["filename"].startswith("connector/website/")
        ]
        assert len(docs) == 2
        assert all(doc["status"] == "completed" for doc in docs)

        # Unchanged content must be skipped on the next run, exactly once.
        second = client.post(f"/api/v1/sources/{src['id']}/sync", headers=auth_headers(token))
        assert second.status_code == 202
        second_id = second.json()["id"]

        def second_done():
            runs = client.get(f"/api/v1/sources/{src['id']}/syncs", headers=auth_headers(token)).json()
            match = [run for run in runs if run["id"] == second_id]
            return bool(match) and match[0]["status"] in ("succeeded", "failed")

        assert _wait_for(second_done), "second sync did not finish in time"
        runs = client.get(f"/api/v1/sources/{src['id']}/syncs", headers=auth_headers(token)).json()
        latest = next(run for run in runs if run["id"] == second_id)
        assert latest["status"] == "succeeded", latest
        assert latest["fetched"] == 2
        assert latest["skipped"] == 2
        assert latest["ingested"] == 0

    def test_worker_opens_and_closes_its_own_session(self, monkeypatch):
        from app.db import session as db_session_module

        names: list[str] = []
        closed: list[bool] = []

        class FakeSession:
            def close(self) -> None:
                closed.append(True)

        def fake_process(db, document_id, job_id=None, worker_name=None):
            names.append(worker_name or "")
            return None

        monkeypatch.setattr(db_session_module, "SessionLocal", lambda: FakeSession())
        monkeypatch.setattr(connectors_service, "process_document_job", fake_process)

        ok, error = connectors_service._run_item_ingestion(
            uuid.uuid4(), uuid.uuid4(), "website", "item-0"
        )
        assert ok is True and error is None
        assert names == ["connector:website"]
        assert closed == [True]

    def test_worker_failure_is_classified_and_closes_session(self, monkeypatch):
        from app.db import session as db_session_module

        closed: list[bool] = []

        class FakeSession:
            def close(self) -> None:
                closed.append(True)

        def boom(*args, **kwargs):
            raise TimeoutError("read timed out after 30s")

        monkeypatch.setattr(db_session_module, "SessionLocal", lambda: FakeSession())
        monkeypatch.setattr(connectors_service, "process_document_job", boom)

        ok, error = connectors_service._run_item_ingestion(
            uuid.uuid4(), uuid.uuid4(), "rest", "item-9"
        )
        assert ok is False
        assert error is not None and "CONNECTION_TIMEOUT" in error
        assert closed == [True]


class TestSharedEmbeddingCache:
    def setup_method(self):
        clear_shared_caches()

    def test_pipeline_instances_share_one_cache(self):
        cache_a = get_shared_cache("hashing", "m", 8)
        cache_b = get_shared_cache("hashing", "m", 8)
        assert cache_a is cache_b
        assert get_shared_cache("hashing", "m", 16) is not cache_a

        from app.rag.embeddings.provider import RagEmbeddingProvider

        provider = SimpleNamespace(name="hashing", model="m", dimensions=8, embed=lambda texts: [[0.1] * 8 for _ in texts])
        first = RagEmbeddingProvider(provider=provider)
        second = RagEmbeddingProvider(provider=provider)
        first.embed_documents(["shared text"])
        hits_before = first.cache.hits
        second.embed_documents(["shared text"])
        assert second.cache.hits == hits_before + 1


class TestEmbeddingBatching:
    class _Provider:
        name = "stub"
        model = "stub"
        dimensions = 2

        def __init__(self) -> None:
            self.batches: list[list[str]] = []

        def embed(self, texts):
            self.batches.append(list(texts))
            time.sleep(0.02)
            return [[float(len(text)), 1.0] for text in texts]

    def test_parallel_batches_preserve_input_order(self):
        provider = self._Provider()
        texts = [f"text-{index}" for index in range(8)]
        vectors = embed_batched(provider, texts, batch_size=2, max_workers=4)
        assert [int(vector[0]) for vector in vectors] == [len(text) for text in texts]
        assert len(provider.batches) == 4

    def test_parallel_batches_are_faster_than_sequential(self):
        texts = [f"item-{index}" for index in range(8)]
        sequential = self._Provider()
        start = time.monotonic()
        embed_batched(sequential, texts, batch_size=2, max_workers=1)
        sequential_elapsed = time.monotonic() - start

        parallel = self._Provider()
        start = time.monotonic()
        embed_batched(parallel, texts, batch_size=2, max_workers=4)
        parallel_elapsed = time.monotonic() - start

        assert parallel_elapsed < sequential_elapsed
        assert parallel.batches == sequential.batches


class TestVectorUpsertBatching:
    def test_points_are_upserted_in_bounded_batches(self, monkeypatch):
        from app.services.vector_index import QdrantVectorIndex

        sizes: list[int] = []

        class FakeClient:
            def upsert(self, collection_name, points, wait=True):
                sizes.append(len(points))
                return SimpleNamespace(status="completed")

        index = QdrantVectorIndex(dimensions=2)
        index._client = FakeClient()
        monkeypatch.setattr(index, "ensure_collection", lambda: None)
        monkeypatch.setattr(settings, "vector_upsert_batch_size", 2)

        chunks = [
            {
                "chunk_id": str(uuid.uuid4()),
                "organization_id": str(uuid.uuid4()),
                "document_id": str(uuid.uuid4()),
                "text": f"chunk {index_}",
                "index": index_,
            }
            for index_ in range(5)
        ]
        vectors = [[0.1, 0.2] for _ in chunks]
        upserted = index.upsert_chunks(chunks, vectors)
        assert upserted == 5
        assert sizes == [2, 2, 1]

    def test_batcher_rejects_short_provider_response(self):
        class ShortProvider:
            name = "short"
            model = "short"
            dimensions = 2

            def embed(self, texts):
                return [[0.0, 0.0]]

        with pytest.raises(Exception):
            embed_batched(ShortProvider(), ["a", "b"], batch_size=2, max_workers=2)


class TestIncrementalSync:
    def test_last_synced_at_is_passed_as_watermark(self, client, db_session, monkeypatch):
        from datetime import datetime, timezone

        source = _make_source(client, "inc-a@example.com", "IncOrgA")
        source.last_synced_at = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        db_session.commit()
        seen: dict[str, str | None] = {}

        class Recorder(_FakeConnector):
            def fetch(self, ctx, max_items: int = 200):
                seen["since"] = ctx.since_iso
                return list(super().fetch(ctx, max_items))

        monkeypatch.setattr(connectors_service, "_effective_concurrency", lambda _db: 1)
        monkeypatch.setattr(connectors_service, "_run_item_ingestion", lambda *args: (True, None))
        result = _run_sync(monkeypatch, db_session, source, Recorder(1))

        assert result["ingested"] == 1
        assert seen["since"] == "2026-01-02T03:04:05+00:00"

    def test_source_without_previous_sync_has_no_watermark(self, client, db_session, monkeypatch):
        source = _make_source(client, "inc-b@example.com", "IncOrgB")
        seen: dict[str, str | None] = {}

        class Recorder(_FakeConnector):
            def fetch(self, ctx, max_items: int = 200):
                seen["since"] = ctx.since_iso
                return list(super().fetch(ctx, max_items))

        monkeypatch.setattr(connectors_service, "_effective_concurrency", lambda _db: 1)
        monkeypatch.setattr(connectors_service, "_run_item_ingestion", lambda *args: (True, None))
        _run_sync(monkeypatch, db_session, source, Recorder(1))

        assert seen["since"] is None


class TestConcurrencySettingsBounds:
    def test_settings_reject_out_of_range(self):
        from app.core.config import Settings

        with pytest.raises(ValueError):
            Settings(connector_ingest_concurrency=17)
        with pytest.raises(ValueError):
            Settings(connector_ingest_concurrency=0)
        with pytest.raises(ValueError):
            Settings(embedding_max_concurrency=17)
        with pytest.raises(ValueError):
            Settings(vector_upsert_batch_size=4096)

    def test_rag_config_rejects_out_of_range(self):
        from app.rag.config import ConfigurationError, RagConfig

        with pytest.raises(ConfigurationError):
            RagConfig(embedding_max_concurrency=17).validate()
        with pytest.raises(ConfigurationError):
            RagConfig(vector_upsert_batch_size=0).validate()
