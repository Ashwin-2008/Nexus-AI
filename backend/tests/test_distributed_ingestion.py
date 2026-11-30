"""Distributed ingestion: cache, locks, checkpoints, outbox and recovery.

These tests deliberately avoid tmp_path (the Windows sandbox denies pytest
temp roots) and never require a live Redis, Qdrant, PostgreSQL or SMTP server.
"""
from __future__ import annotations

import base64
import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.models.connector import ConnectorSyncJob, DataSource
from app.models.document import Document, DocumentChunk, DocumentStatus
from app.models.index_outbox import IndexOutbox
from app.rag.embeddings.cache import EmbeddingCache, LayeredEmbeddingCache
from app.rag.embeddings.distributed_cache import RedisEmbeddingCache, validate_cached_vector
from app.services.embeddings import OpenAICompatibleEmbeddingProvider
from app.services import connectors_service
from app.services.coordination import SourceLock
from app.services.connectors import ConnectorContext, ConnectorItem
from app.services.connectors.base import EmailConnector, GitHubConnector, PostgresConnector
from app.services.index_reconciliation import (
    create_index_intent,
    mark_index_persisted,
    mark_vectors_ready,
    reconcile_index,
)
from app.services.vector_index import get_vector_index
from tests.test_ingestion_concurrency import _make_source, _run_sync


class FakeRedis:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.fail = False

    def _check(self) -> None:
        if self.fail:
            raise ConnectionError("redis down")

    def mget(self, keys):
        self._check()
        return [self.data.get(key) for key in keys]

    def set(self, key, value, nx=False, px=None, ex=None):
        self._check()
        if nx and key in self.data:
            return False
        self.data[key] = value
        if ex:
            self.ttls[key] = ex
        if px:
            self.ttls[key] = px // 1000
        return True

    def pipeline(self, transaction=False):
        return FakePipeline(self)

    def eval(self, script, numkeys, key, token, ttl_ms=None):
        self._check()
        if self.data.get(key) == token:
            if ttl_ms is None:
                self.data.pop(key, None)
            else:
                self.ttls[key] = int(ttl_ms) // 1000
            return 1
        return 0

    def scan_iter(self, match=None, count=500):
        self._check()
        prefix = (match or "").rstrip("*")
        for key in list(self.data):
            if key.startswith(prefix):
                yield key


class FakePipeline:
    def __init__(self, redis: FakeRedis) -> None:
        self.redis = redis
        self.ops: list[tuple] = []

    def set(self, key, value, ex=None):
        self.ops.append((key, value, ex))
        return self

    def execute(self):
        self.redis._check()
        for key, value, ex in self.ops:
            self.redis.data[key] = value
            if ex:
                self.redis.ttls[key] = ex
        return [True for _ in self.ops]


class CheckpointConnector:
    type_name = "website"

    def __init__(self, text: str = "Checkpoint content for this source.", checkpoint=None, fail_last=False):
        self.text = text
        self.checkpoint = checkpoint
        self.fail_last = fail_last

    def validate(self, ctx):
        return None

    def fetch(self, ctx, max_items=200):
        if self.text:
            yield ConnectorItem(external_id="item-1", title="Item 1", text=self.text)
        if self.fail_last:
            yield ConnectorItem(external_id="item-2", title="Item 2", text="Failing item content")

    def next_checkpoint(self, ctx, items):
        return self.checkpoint


class TestDistributedEmbeddingCache:
    def test_round_trip_validation_and_ttl(self):
        redis = FakeRedis()
        cache = RedisEmbeddingCache(redis, "nexus:emb:test", ttl_seconds=120)
        key = ("hashing", "hash-256", 3, "digest-1")
        cache.put_many([(key, [0.1, 0.2, 0.3])])
        assert cache.get_many([key])[key] == [0.1, 0.2, 0.3]
        assert all(ttl == 120 for ttl in redis.ttls.values())
        assert cache.hits == 1

    def test_corrupt_dimension_and_nonfinite_values_are_rejected(self):
        assert validate_cached_vector("[0.1, 0.2]", 3) is None
        assert validate_cached_vector(json.dumps([0.1, float("nan"), 0.3]), 3) is None
        assert validate_cached_vector(json.dumps([0, 0, 0]), 3) is None
        assert validate_cached_vector(json.dumps([0.1, True, 0.3]), 3) is None
        assert validate_cached_vector(json.dumps([0.1, 0.2, 0.3]), 3) == [0.1, 0.2, 0.3]

        redis = FakeRedis()
        cache = RedisEmbeddingCache(redis, "ns", ttl_seconds=60)
        key = ("p", "m", 3, "d")
        redis.data["ns:d"] = "not-json"
        assert cache.get_many([key]) == {}
        assert cache.misses == 1

    def test_redis_failure_degrades_to_miss(self):
        redis = FakeRedis()
        cache = RedisEmbeddingCache(redis, "ns", ttl_seconds=60)
        redis.fail = True
        assert cache.get_many([("p", "m", 3, "d")]) == {}
        cache.put_many([(("p", "m", 3, "d"), [0.1, 0.2, 0.3])])
        assert cache.errors == 2

    def test_duplicate_miss_coalescing(self):
        redis = FakeRedis()
        cache = RedisEmbeddingCache(redis, "ns", ttl_seconds=60)
        key = ("p", "m", 3, "d")
        token = cache.acquire_miss_lock(key)
        assert token
        assert cache.acquire_miss_lock(key) is None
        cache.release_miss_lock(key, token)
        assert cache.acquire_miss_lock(key) is not None

    def test_layered_cache_local_tier_avoids_distributed_reads(self):
        local = EmbeddingCache(max_entries=10)
        layered = LayeredEmbeddingCache(local, None)
        key = ("p", "m", 3, "d")
        layered.put_many([(key, [0.5, 0.5, 0.5])])
        first = layered.get_many([key])
        second = layered.get_many([key])
        assert first[key] == second[key] == [0.5, 0.5, 0.5]
        assert layered.hits >= 2


class TestSourceLocks:
    def test_lock_is_exclusive_and_released(self, monkeypatch):
        redis = FakeRedis()
        monkeypatch.setattr("app.services.coordination.redis_client", lambda: redis)
        first = SourceLock("nexus:lock:source:test", ttl_seconds=60)
        second = SourceLock("nexus:lock:source:test", ttl_seconds=60)
        assert first.acquire()
        assert not second.acquire()
        assert first.release()
        assert second.acquire()

    def test_renewal_extends_only_the_owner(self, monkeypatch):
        redis = FakeRedis()
        monkeypatch.setattr("app.services.coordination.redis_client", lambda: redis)
        lock = SourceLock("nexus:lock:source:renew", ttl_seconds=60)
        other = SourceLock("nexus:lock:source:renew", ttl_seconds=60, token="other")
        assert lock.acquire()
        assert lock.renew()
        assert not other.renew()
        assert "nexus:lock:source:renew" in redis.data

    def test_expired_lock_cannot_be_renewed_or_released(self, monkeypatch):
        redis = FakeRedis()
        monkeypatch.setattr("app.services.coordination.redis_client", lambda: redis)
        lock = SourceLock("nexus:lock:source:expired", ttl_seconds=60)
        assert lock.acquire()
        redis.data.pop("nexus:lock:source:expired")  # TTL elapsed
        assert not lock.renew()
        assert not lock.release()

    def test_lost_lock_blocks_checkpoint_advance(self, client, db_session, monkeypatch):
        source = _make_source(client, "lost-user@example.com", "LostOrg")
        db_source = db_session.get(DataSource, source.id)
        db_source.sync_checkpoint = json.dumps({"cursor": "old"})
        db_session.commit()
        monkeypatch.setattr(connectors_service, "get_connector", lambda _type: CheckpointConnector(checkpoint={"cursor": "new"}))
        monkeypatch.setattr(
            connectors_service,
            "_run_item_ingestion",
            lambda document_id, ingestion_id, source_type, external_id: (True, None),
        )
        monkeypatch.setattr(
            connectors_service,
            "secure_store",
            lambda org_id, filename, data, content_type=None: (f"stub://{filename}", "local"),
        )
        job = ConnectorSyncJob(
            data_source_id=source.id,
            organization_id=source.organization_id,
            status="queued",
        )
        db_session.add(job)
        db_session.commit()
        lost = SimpleNamespace(lost=True, start_renewal=lambda: None, release=lambda: True)
        result = connectors_service.sync_data_source(db_session, source, job, lock=lost)
        assert result["status"] == "succeeded"
        assert json.loads(db_session.get(DataSource, source.id).sync_checkpoint) == {"cursor": "old"}

    def test_only_one_worker_claims_a_queued_job(self, client, db_session, monkeypatch):
        source = _make_source(client, "claim-user@example.com", "ClaimOrg")
        job = ConnectorSyncJob(
            data_source_id=source.id,
            organization_id=source.organization_id,
            status="queued",
        )
        db_session.add(job)
        db_session.commit()
        calls: list[str] = []
        monkeypatch.setattr(
            connectors_service,
            "sync_data_source",
            lambda *args, **kwargs: calls.append("ran") or {"status": "succeeded"},
        )
        connectors_service.run_sync_job_by_id(source.id, job.id)
        connectors_service.run_sync_job_by_id(source.id, job.id)
        assert calls == ["ran"]

    def test_duplicate_sync_is_rejected_without_flagging_source(self, client, db_session, monkeypatch):
        source = _make_source(client, "lock-user@example.com", "LockOrg")
        job = ConnectorSyncJob(
            data_source_id=source.id, organization_id=source.organization_id, status="queued"
        )
        db_session.add(job)
        db_session.commit()
        monkeypatch.setattr(connectors_service, "acquire_source_lock", lambda *a, **k: None)
        result = connectors_service.sync_data_source(db_session, source, job)
        assert result["status"] == "failed"
        assert "LOCK_HELD" in result["error"]
        fresh_source = db_session.get(DataSource, source.id)
        fresh_job = db_session.get(ConnectorSyncJob, job.id)
        assert fresh_source.last_sync_status is None
        assert fresh_job.status == "failed"

    def test_owner_token_guards_checkpoint_writes(self, client, db_session):
        source = _make_source(client, "owner-user@example.com", "OwnerOrg")
        job = ConnectorSyncJob(
            data_source_id=source.id,
            organization_id=source.organization_id,
            status="running",
            owner_token="new-owner",
        )
        db_session.add(job)
        db_session.commit()
        saved = connectors_service._save_checkpoint(
            db_session, source.id, job.id, "stale-owner", {"cursor": "old"}, None
        )
        assert saved is False
        assert db_session.get(DataSource, source.id).sync_checkpoint is None
        saved = connectors_service._save_checkpoint(
            db_session, source.id, job.id, "new-owner", {"cursor": "new"}, None
        )
        assert saved is True
        assert json.loads(db_session.get(DataSource, source.id).sync_checkpoint) == {"cursor": "new"}


class TestSyncCheckpointLifecycle:
    def test_successful_sync_persists_connector_checkpoint(self, client, db_session, monkeypatch):
        source = _make_source(client, "cp-user@example.com", "CpOrg")
        monkeypatch.setattr(
            connectors_service,
            "_run_item_ingestion",
            lambda document_id, ingestion_id, source_type, external_id: (True, None),
        )
        connector = CheckpointConnector(checkpoint={"cursor": "row-42"})
        result = _run_sync(monkeypatch, db_session, source, connector)
        assert result["status"] == "succeeded"
        fresh = db_session.get(DataSource, source.id)
        assert json.loads(fresh.sync_checkpoint) == {"cursor": "row-42"}
        assert fresh.last_synced_at is not None

    def test_partial_sync_does_not_advance_checkpoint(self, client, db_session, monkeypatch):
        source = _make_source(client, "partial-user@example.com", "PartialOrg")
        db_source = db_session.get(DataSource, source.id)
        db_source.sync_checkpoint = json.dumps({"cursor": "old"})
        db_session.commit()

        def fake_worker(document_id, ingestion_id, source_type, external_id):
            return (external_id != "item-2"), "simulated item failure"

        monkeypatch.setattr(connectors_service, "_run_item_ingestion", fake_worker)
        connector = CheckpointConnector(
            text="Good item content that is long enough to ingest.",
            checkpoint={"cursor": "new"},
            fail_last=True,
        )
        result = _run_sync(monkeypatch, db_session, source, connector)
        assert result["status"] == "partial"
        fresh = db_session.get(DataSource, source.id)
        assert json.loads(fresh.sync_checkpoint) == {"cursor": "old"}

    def test_deletion_marker_removes_document(self, client, db_session, monkeypatch):
        source = _make_source(client, "del-user@example.com", "DelOrg")
        _run_sync(monkeypatch, db_session, source, CheckpointConnector())

        class DeletionConnector:
            type_name = "website"

            def validate(self, ctx):
                return None

            def fetch(self, ctx, max_items=200):
                yield ConnectorItem(
                    external_id="item-1",
                    title="Item 1",
                    text="",
                    metadata={"__deleted__": True},
                )

            def next_checkpoint(self, ctx, items):
                return None

        result = _run_sync(monkeypatch, db_session, source, DeletionConnector())
        assert result["status"] == "succeeded"
        assert result["deleted"] == 1
        remaining = (
            db_session.query(Document)
            .filter(Document.source_id == source.id, Document.filename.like("%item-1%"))
            .count()
        )
        assert remaining == 0

class TestIncrementalConnectors:
    def test_website_etag_304_and_deletion(self):
        from app.services.connectors import get_connector
        from tests.test_distributed_helpers import WebsiteServer

        server = WebsiteServer()
        with server.running():
            ctx = ConnectorContext({"base_url": server.url, "max_pages": 5}, {})
            connector = get_connector("website")
            first = list(connector.fetch(ctx))
            checkpoint = connector.next_checkpoint(ctx, first)
            assert len(first) == 1
            assert checkpoint["pages"][server.url]["etag"] == '"v1"'

            ctx2 = ConnectorContext(
                {"base_url": server.url, "max_pages": 5}, {}, checkpoint=checkpoint
            )
            assert list(get_connector("website").fetch(ctx2)) == []

            server.bump()
            ctx3 = ConnectorContext(
                {"base_url": server.url, "max_pages": 5}, {}, checkpoint=checkpoint
            )
            changed = list(get_connector("website").fetch(ctx3))
            assert len(changed) == 1
            assert "version two" in changed[0].text.lower()

            server.pages.clear()
            ctx4 = ConnectorContext(
                {"base_url": server.url, "max_pages": 5}, {}, checkpoint=checkpoint
            )
            deleted = list(get_connector("website").fetch(ctx4))
            assert len(deleted) == 1
            assert deleted[0].metadata.get("__deleted__") is True

    def test_github_tree_sha_shortcut_and_deletions(self, monkeypatch):
        tree = {
            "sha": "tree-1",
            "truncated": False,
            "tree": [{"type": "blob", "path": "docs/a.md", "sha": "blob-1", "size": 12}],
        }
        calls = {"content": 0}

        class Response:
            def __init__(self, payload, status_code=200):
                self._payload = payload
                self.status_code = status_code

            def json(self):
                return self._payload

        class Client:
            def __init__(self, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def get(self, url, headers=None):
                if "git/trees" in url:
                    return Response(tree)
                calls["content"] += 1
                return Response(
                    {"encoding": "base64", "content": base64.b64encode(b"# Doc content").decode()}
                )

        import app.services.connectors.base as base

        monkeypatch.setattr(base.httpx, "Client", lambda **kwargs: Client(**kwargs))
        ctx = ConnectorContext({"repo": "acme/docs", "branch": "main"}, {})
        connector = GitHubConnector()
        items = list(connector.fetch(ctx))
        assert len(items) == 1
        checkpoint = connector.next_checkpoint(ctx, items)
        assert checkpoint["tree_sha"] == "tree-1"
        assert checkpoint["files"]["docs/a.md"] == "blob-1"

        ctx2 = ConnectorContext(
            {"repo": "acme/docs", "branch": "main"}, {}, checkpoint=checkpoint
        )
        assert list(GitHubConnector().fetch(ctx2)) == []
        assert calls["content"] == 1

        tree = {"sha": "tree-2", "truncated": False, "tree": []}
        ctx3 = ConnectorContext(
            {"repo": "acme/docs", "branch": "main"}, {}, checkpoint=checkpoint
        )
        deleted = list(GitHubConnector().fetch(ctx3))
        assert len(deleted) == 1
        assert deleted[0].external_id.endswith("docs/a.md")
        assert deleted[0].metadata.get("__deleted__") is True

    def test_sql_incremental_cursor_binds_parameter(self, monkeypatch):
        captured = {}

        class Result:
            def keys(self):
                return ["id", "title", "content", "updated_at"]

            def fetchmany(self, count):
                return [
                    (1, "A", "First row", datetime(2024, 1, 1, tzinfo=timezone.utc)),
                    (2, "B", "Second row", datetime(2024, 1, 2, tzinfo=timezone.utc)),
                ]

        class Connection:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, statement, params):
                captured["sql"] = str(statement)
                captured["params"] = params
                return Result()

        class Engine:
            def connect(self):
                return Connection()

            def dispose(self):
                return None

        import sqlalchemy as sa

        monkeypatch.setattr(sa, "create_engine", lambda *a, **k: Engine())
        ctx = ConnectorContext(
            {
                "connection_url": "postgresql://user:pass@localhost/db",
                "query": "SELECT id, title, content, updated_at FROM docs",
                "incremental_column": "updated_at",
            },
            {},
            checkpoint={"cursor": "2023-12-31T00:00:00+00:00"},
        )
        connector = PostgresConnector()
        items = list(connector.fetch(ctx))
        assert len(items) == 2
        assert "> :nexus_since" in captured["sql"]
        assert "ORDER BY" in captured["sql"]
        assert captured["params"]["nexus_since"].startswith("2023-12-31")
        checkpoint = connector.next_checkpoint(ctx, items)
        assert checkpoint["cursor"].startswith("2024-01-02")
        assert checkpoint["authoritative"] is False

    def test_sql_empty_incremental_is_success(self, monkeypatch):
        class Result:
            def keys(self):
                return ["id", "title", "content", "updated_at"]

            def fetchmany(self, count):
                return []

        class Connection:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, statement, params):
                return Result()

        class Engine:
            def connect(self):
                return Connection()

            def dispose(self):
                return None

        import sqlalchemy as sa

        monkeypatch.setattr(sa, "create_engine", lambda *a, **k: Engine())
        ctx = ConnectorContext(
            {
                "connection_url": "postgresql://user:pass@localhost/db",
                "query": "SELECT id, title, content, updated_at FROM docs",
                "incremental_column": "updated_at",
            },
            {},
            checkpoint={"cursor": "2024-01-02T00:00:00+00:00"},
        )
        assert list(PostgresConnector().fetch(ctx)) == []

    def test_imap_uidvalidity_and_uid_incremental(self, monkeypatch):
        from email.message import EmailMessage

        def message(uid: int, subject: str) -> bytes:
            msg = EmailMessage()
            msg["Subject"] = subject
            msg["From"] = "sender@example.com"
            msg["Date"] = "Mon, 01 Jan 2024 00:00:00 +0000"
            msg["Message-ID"] = f"<{subject}@example.com>"
            msg.set_content(f"Body for {subject}")
            return msg.as_bytes()

        class FakeIMAP:
            def __init__(self):
                self.searches: list[str] = []
                self.uidvalidity = 77

            def select(self, folder):
                return "OK", [b"1"]

            def response(self, name):
                return "OK", [str(self.uidvalidity).encode()]

            def uid(self, command, *args):
                if command == "SEARCH":
                    self.searches.append(args[-1])
                    return "OK", [b"7" if str(args[-1]).startswith("UID ") else b"3 5"]
                uid = int(args[0])
                subject = f"Message {uid}"
                return "OK", [(f"1 (UID {uid} RFC822 {{100}}".encode(), message(uid, subject))]

            def logout(self):
                return "BYE", []

        imap = FakeIMAP()
        monkeypatch.setattr(EmailConnector, "_connect", lambda self, ctx: imap)
        ctx = ConnectorContext(
            {"host": "imap.example.com", "folder": "INBOX"},
            {"username": "u", "password": "p"},
        )
        connector = EmailConnector()
        items = list(connector.fetch(ctx))
        assert len(items) == 2
        checkpoint = connector.next_checkpoint(ctx, items)
        assert checkpoint["uidvalidity"] == 77
        assert checkpoint["last_uid"] == 5

        imap.searches.clear()
        ctx2 = ConnectorContext(
            {"host": "imap.example.com", "folder": "INBOX"},
            {"username": "u", "password": "p"},
            checkpoint=checkpoint,
        )
        assert len(list(EmailConnector().fetch(ctx2))) == 1
        assert imap.searches and imap.searches[0] == "UID 6:*"

        imap.uidvalidity = 88
        imap.searches.clear()
        ctx3 = ConnectorContext(
            {"host": "imap.example.com", "folder": "INBOX"},
            {"username": "u", "password": "p"},
            checkpoint=checkpoint,
        )
        list(EmailConnector().fetch(ctx3))
        assert imap.searches[0] == "ALL"


def _completed_document(client, db_session, email: str, org: str) -> Document:
    source = _make_source(client, email, org)
    doc = Document(
        organization_id=source.organization_id,
        uploaded_by=source.created_by,
        filename="note.txt",
        content_type="text/plain",
        file_size=100,
        storage_path="stub://note.txt",
        status=DocumentStatus.completed,
        version=1,
        access_scope="organization",
    )
    db_session.add(doc)
    db_session.commit()
    return doc


def _add_chunks(db_session, doc: Document, count: int = 2) -> list[DocumentChunk]:
    chunks = []
    now = datetime.now(timezone.utc)
    for index in range(count):
        chunk = DocumentChunk(
            organization_id=doc.organization_id,
            document_id=doc.id,
            chunk_index=index,
            text=f"Chunk {index} contains unique searchable words about region {index}.",
            char_start=0,
            char_end=60,
            content_hash=f"hash-{index}",
            chunk_strategy="recursive",
            document_version=1,
            access_scope="organization",
            embedding_provider="hashing",
            embedding_model="hashing-256",
            indexed_at=now,
        )
        db_session.add(chunk)
        chunks.append(chunk)
    db_session.commit()
    return chunks


class TestIndexOutboxReconciliation:
    def test_intent_is_committed_before_vectors_and_done_is_transactional(self, client, db_session):
        doc = _completed_document(client, db_session, "outbox-tx@example.com", "OutboxTx")
        chunks = _add_chunks(db_session, doc)
        outbox = create_index_intent(
            db_session, doc, [str(chunk.id) for chunk in chunks], "hash", len(chunks)
        )
        assert db_session.get(IndexOutbox, outbox.id).status == "pending"
        mark_vectors_ready(db_session, outbox)
        assert db_session.get(IndexOutbox, outbox.id).status == "vectors_ready"
        mark_index_persisted(db_session, outbox)
        db_session.rollback()
        assert db_session.get(IndexOutbox, outbox.id).status == "vectors_ready"

    def test_reconcile_reembeds_missing_and_deletes_orphans(self, client, db_session):
        doc = _completed_document(client, db_session, "outbox-fix@example.com", "OutboxFix")
        chunks = _add_chunks(db_session, doc)
        outbox = create_index_intent(
            db_session, doc, [str(chunk.id) for chunk in chunks], "hash", len(chunks)
        )
        index = get_vector_index(dimensions=256)
        index.delete_document(str(doc.organization_id), str(doc.id))
        orphan = str(uuid.uuid4())
        index.upsert_chunks(
            [
                {
                    "chunk_id": orphan,
                    "document_id": str(doc.id),
                    "organization_id": str(doc.organization_id),
                    "index": 99,
                    "text": "orphan",
                }
            ],
            [[0.1] * 256],
        )
        stats = reconcile_index(db_session, grace_seconds=0, index=index)
        assert stats["checked"] == 1
        assert stats["reindexed"] == 1
        point_ids = index.existing_point_ids(str(doc.organization_id), str(doc.id))
        assert orphan not in point_ids
        assert point_ids == {str(chunk.id) for chunk in chunks}
        db_session.refresh(outbox)
        assert outbox.status == "done"
        assert outbox.last_error is None

    def test_exhausted_attempts_are_not_rescanned(self, client, db_session):
        from app.core.config import settings

        doc = _completed_document(client, db_session, "outbox-dead@example.com", "OutboxDead")
        chunks = _add_chunks(db_session, doc)
        outbox = create_index_intent(
            db_session, doc, [str(chunk.id) for chunk in chunks], "hash", len(chunks)
        )
        outbox.status = "failed"
        outbox.attempts = settings.index_outbox_max_attempts
        outbox.available_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        outbox.last_error = "permanent qdrant failure"
        db_session.commit()
        stats = reconcile_index(db_session, grace_seconds=0, index=get_vector_index(dimensions=256))
        assert stats["checked"] == 0
        db_session.refresh(outbox)
        assert outbox.status == "failed"
        assert outbox.attempts == settings.index_outbox_max_attempts

    def test_qdrant_failure_is_retried_then_recovered(self, client, db_session, monkeypatch):
        doc = _completed_document(client, db_session, "outbox-retry@example.com", "OutboxRetry")
        chunks = _add_chunks(db_session, doc)
        outbox = create_index_intent(
            db_session, doc, [str(chunk.id) for chunk in chunks], "hash", len(chunks)
        )
        index = get_vector_index(dimensions=256)
        index.delete_document(str(doc.organization_id), str(doc.id))
        original = index.upsert_chunks
        attempts = {"count": 0}

        def flaky(chunks_payload, vectors):
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise RuntimeError("qdrant outage")
            return original(chunks_payload, vectors)

        monkeypatch.setattr(index, "upsert_chunks", flaky)
        stats = reconcile_index(db_session, grace_seconds=0, index=index)
        assert stats["retried"] == 1
        db_session.refresh(outbox)
        assert outbox.status == "pending"
        assert outbox.attempts == 1
        assert "qdrant outage" in (outbox.last_error or "")
        outbox.available_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db_session.commit()
        stats = reconcile_index(db_session, grace_seconds=0, index=index)
        assert stats["reindexed"] == 1
        db_session.refresh(outbox)
        assert outbox.status == "done"


def test_vector_delete_failure_keeps_source_document(client, db_session, monkeypatch):
    source = _make_source(client, "delete-failure@example.com", "DeleteFailure")
    doc = Document(
        organization_id=source.organization_id,
        uploaded_by=source.created_by,
        filename="connector/website/page-1.txt",
        content_type="text/plain",
        file_size=10,
        storage_path="stub://page-1.txt",
        status=DocumentStatus.completed,
        version=1,
        access_scope="organization",
        source_id=source.id,
        doc_metadata=json.dumps({"external_id": "page-1"}),
    )
    db_session.add(doc)
    db_session.commit()
    db_session.add(
        DocumentChunk(
            organization_id=source.organization_id,
            document_id=doc.id,
            chunk_index=0,
            text="still here",
            char_start=0,
            char_end=9,
            content_hash="hash",
            chunk_strategy="recursive",
            document_version=1,
            access_scope="organization",
        )
    )
    db_session.commit()
    index = get_vector_index(dimensions=256)

    def boom(*args, **kwargs):
        raise RuntimeError("qdrant unavailable")

    monkeypatch.setattr(index, "delete_document", boom)
    with pytest.raises(RuntimeError, match="qdrant unavailable"):
        connectors_service._delete_source_document(
            db_session, source.organization_id, source.id, "website", "page-1"
        )
    db_session.expire_all()
    assert db_session.get(Document, doc.id) is not None
    assert db_session.query(DocumentChunk).filter(DocumentChunk.document_id == doc.id).count() == 1


class TestEmbeddingFailureRecovery:
    def _provider(self) -> OpenAICompatibleEmbeddingProvider:
        return OpenAICompatibleEmbeddingProvider(
            base_url="http://fake.local/v1",
            api_key="test-key",
            model="fake-model",
            dimensions=3,
            max_retries=3,
        )

    def test_rate_limit_is_retried(self, monkeypatch):
        calls = {"count": 0}

        class Success:
            status_code = 200

            def raise_for_status(self):
                return None

            def json(self):
                return {"data": [{"embedding": [0.1, 0.2, 0.3]}]}

        def post(*args, **kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                return SimpleNamespace(status_code=429, raise_for_status=lambda: None)
            return Success()

        monkeypatch.setattr("app.services.embeddings.httpx.post", post)
        monkeypatch.setattr("app.services.embeddings.time.sleep", lambda seconds: None)
        assert self._provider().embed(["hello"]) == [[0.1, 0.2, 0.3]]
        assert calls["count"] == 2

    def test_timeout_is_retried(self, monkeypatch):
        calls = {"count": 0}

        class Success:
            status_code = 200

            def raise_for_status(self):
                return None

            def json(self):
                return {"data": [{"embedding": [0.4, 0.5, 0.6]}]}

        def post(*args, **kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                raise TimeoutError("read timed out")
            return Success()

        monkeypatch.setattr("app.services.embeddings.httpx.post", post)
        monkeypatch.setattr("app.services.embeddings.time.sleep", lambda seconds: None)
        assert self._provider().embed(["hello"]) == [[0.4, 0.5, 0.6]]
        assert calls["count"] == 2

    def test_exhausted_rate_limit_raises_after_retries(self, monkeypatch):
        calls = {"count": 0}

        def post(*args, **kwargs):
            calls["count"] += 1
            return SimpleNamespace(status_code=429, raise_for_status=lambda: None)

        monkeypatch.setattr("app.services.embeddings.httpx.post", post)
        monkeypatch.setattr("app.services.embeddings.time.sleep", lambda seconds: None)
        from app.services.embeddings import EmbeddingError

        with pytest.raises(EmbeddingError):
            self._provider().embed(["hello"])
        assert calls["count"] == 3

