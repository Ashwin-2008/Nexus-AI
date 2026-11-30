# Ingestion & Synchronization Performance

Last updated: 2026-11-30
Milestone: 2 — production-grade distributed ingestion optimization.
Scope: connector fetch, sync coordination, embedding cache, document pipeline,
vector indexing, PostgreSQL persistence and recovery.

This pass preserves retrieval, chunking, citations, organization isolation, API
contracts and connector semantics. Every optimization is bounded by a validated
setting and can be disabled without changing document content.

## 1. Architecture

```text
POST /sources/{id}/sync  (optional Idempotency-Key header)
  -> ConnectorSyncJob queued, unique (source, idempotency_key)
  -> Celery sync_connector [connectors queue]
     fallback: FastAPI BackgroundTasks run_sync_job_by_id
        atomic claim: queued -> running + owner_token
  -> sync_data_source()
       acquire Redis source lock (TTL + renewal); local fallback
       connector.fetch(since, checkpoint)
       prepare items: dedupe by content_hash, store bytes, Document + IngestionJob
       bounded ThreadPoolExecutor: CONNECTOR_INGEST_CONCURRENCY
         process_document_job() in its own Session
           load -> validate -> parse -> normalize -> metadata -> dedupe/version
           chunk -> embed (local LRU -> Redis shared) -> vector upsert
           PostgreSQL chunk rows + outbox done in one transaction
       explicit deletion markers / authoritative full listing
       persist new checkpoint only when the sync fully succeeded

reconcile_index (Celery beat or scripts/reconcile_index.py)
  -> pending/vectors_ready outbox rows
     compare PostgreSQL chunk ids with Qdrant point ids
     re-embed missing points from stored chunk text
     delete orphan points
     done only after chunk rows exist; retry with backoff
```

Queues remain `connectors`, `ingestion`, `agents` and `default`. The outbox
reconciler runs on the ingestion queue.

Key files:

| Concern | File |
| --- | --- |
| Connector contract, ETag/GitHub/SQL/IMAP incremental fetch | `backend/app/services/connectors/base.py` |
| Sync ownership, checkpoint guard, deletion handling | `backend/app/services/connectors_service.py` |
| Redis/local locks, circuit breaker | `backend/app/services/coordination.py` |
| Distributed embedding cache | `backend/app/rag/embeddings/distributed_cache.py` |
| Local + Redis tiering and miss coalescing | `backend/app/rag/embeddings/cache.py`, `batcher.py` |
| Ingestion pipeline and stage timings | `backend/app/rag/ingestion/pipeline.py` |
| Outbox and reconciliation | `backend/app/services/index_reconciliation.py` |
| Qdrant point scanning/deletion | `backend/app/services/vector_index.py` |
| Migration 0016 | `backend/alembic/versions/0016_distributed_ingestion.py` |
| Stage benchmark | `backend/scripts/benchmark_ingestion_stages.py` |
| Scheduler benchmark | `backend/scripts/benchmark_ingestion.py` |

## 2. Root causes addressed

| # | Baseline problem | Consequence |
| --- | --- | --- |
| B1 | Embedding cache was process-local. | Every API/Celery process and every later sync re-embedded identical text. |
| B2 | Duplicate misses within one batch were not coalesced. | Concurrent documents could issue the same provider request several times. |
| B3 | Two syncs for one source could run at once. | Duplicate work, racing documents, lost counters and checkpoint overwrites. |
| B4 | Sync jobs were insert-only. | A retried HTTP request created a second job for the same user intent. |
| B5 | Every connector fetched the full source. | Unchanged websites, Git repositories and SQL rows were downloaded and parsed again. |
| B6 | No durable cursor/checkpoint per source. | Restarts repeated work; partial syncs could not resume safely. |
| B7 | Deletions at the source were not detected by most connectors. | Stale documents stayed searchable after pages/files/rows were removed. |
| B8 | Vector writes and PostgreSQL chunk rows could diverge. | A Qdrant failure or a failed commit left missing/orphan vectors with no repair path. |
| B9 | Index completion was reported without verifying both stores. | The UI could show an indexed document that was not searchable. |
| B10 | Worker crash, lock expiry and duplicate delivery had no ownership proof. | A stale worker could overwrite progress from a newer sync. |
| B11 | Provider 429/5xx responses were re-raised as permanent EmbeddingError. | Rate limits failed immediately instead of retrying with backoff. |
| B12 | No stage-level benchmark or reproducible failure tests. | Optimization claims could not be separated from synthetic/staging evidence. |

## 3. Distributed embedding cache

The cache is an optimization, never a correctness dependency. A miss, corrupt
value or Redis outage only causes a provider call.

- Tier 1: bounded in-process LRU (`RAG_EMBEDDING_CACHE_SIZE`).
- Tier 2 (optional): Redis keys under
  `nexus:emb:{EMBEDDING_CACHE_VERSION}:{provider}:{model}:{dimensions}:{sha256(text)}`.
- Values are JSON vectors validated on read: exact dimensions, finite numbers,
  not all-zero. Invalid entries are treated as misses and never indexed.
- TTL defaults to 7 days (`EMBEDDING_CACHE_TTL_SECONDS`); Redis maxmemory
  remains the enforcing bound.
- Duplicate misses in a batch are collapsed before the provider call and
  cross-process duplicate misses wait up to 0.75 s for the owner.
- `EMBEDDING_CACHE_BACKEND=auto` uses Redis only when `REDIS_URL` is explicitly
  set and reachable; otherwise memory. `memory` and `redis` force a mode.
- Keys exclude raw text; the digest is computed after the existing normalize
  step, so cached vectors are identical to uncached ones.
- Prometheus: `nexus_rag_embedding_cache_total{tier,outcome}`; provider
  `/rag/status` reports `cache_backend` and `cache_errors`.

Safe rollback: `EMBEDDING_CACHE_BACKEND=memory`. No migration and no change to
stored vectors, chunk ordering or citations.

## 4. Per-source sync coordination

`acquire_source_lock(source_id)` takes a Redis `SET NX PX` lock with
`SOURCE_LOCK_TTL_SECONDS` (default 1800) and renews every
`SOURCE_LOCK_RENEW_SECONDS` (default 60). Release and renew use
compare-and-delete/compare-and-pexpire Lua scripts, so only the owner can
release or extend.

- If Redis is unavailable, a process-local lock is used and a 30 s circuit
  breaker prevents every item from paying a connection timeout.
- `SOURCE_LOCK_ENABLED=false` returns an always-acquired no-op lock: sync
  semantics stay identical while cross-process exclusion is off.
- A contended job fails with `[LOCK_HELD]` and does not mark the source as
  failed; the owner keeps running.
- `ConnectorSyncJob.owner_token` is written in the same atomic
  `queued -> running` UPDATE. Checkpoint persistence also requires the job to
  still be `running` with that owner token.
- `Idempotency-Key` on `POST /sources/{id}/sync` is unique per source; a replay
  returns the existing job before the active-job check.
- A crashed worker leaves a `running` job that `reap_stale_sync_jobs` marks
  failed after the configured stale window; the next sync can proceed.

## 5. Incremental connector capabilities

| Connector | Cursor / checkpoint | Change detection | Deletion detection |
| --- | --- | --- | --- |
| Website | per-URL `ETag` and `Last-Modified` (max 5000 pages) | `304 Not Modified` skips download/ingest | explicit `404/410` for a previously seen URL emits a deletion marker |
| GitHub | tree SHA plus per-blob SHA | unchanged tree short-circuits; unchanged blobs skip content fetch | only on a complete, non-truncated tree and successful full fetch |
| REST | `since_iso` watermark | provider-supplied updates | not inherent; full resync or provider deletes required |
| PostgreSQL | incremental column cursor (ISO timestamp) | `WHERE column > :nexus_since ORDER BY column LIMIT max_rows` | none for incremental; authoritative full query only when row count < `max_rows` |
| MySQL | same as PostgreSQL | same bound parameter and cursor | same limitation and fallback |
| IMAP | `UIDVALIDITY` plus last UID | `UID <last+1>:*` search/fetch | none for UID incremental; UIDVALIDITY change forces a full mailbox fetch |
| Google Drive | existing `since_iso` drive query | provider query | not in this milestone |

Checkpoint safety rules:

- Checkpoint JSON is capped at 256 KB.
- Corrupt or missing checkpoints fall back to a full fetch instead of failing
  the source.
- A checkpoint advances only when the sync status is exactly `succeeded`;
  `partial` and `failed` keep the previous checkpoint.
- SQL and IMAP incremental syncs cannot prove a row/message was deleted. They
  never delete documents from an incremental result; use a documented
  `full_sync` run when the source supports authoritative listings.
- Website/GitHub deletion markers are processed after content ingestion, one
  document at a time, and are not counted as fetched content. Vector deletion
  happens before the PostgreSQL delete; a Qdrant failure leaves the document in
  place and marks the sync `partial` so the marker is retried.

## 6. Durable index outbox and reconciliation

`index_outbox` records one row per document index intent:

```text
pending -> vectors_ready -> done
                    \-> failed (retried until max attempts, then terminal)
```

- `create_index_intent` commits before the pipeline deletes old vectors or
  upserts new ones, so a crash cannot erase the only pointer to pending work.
- `mark_index_persisted` sets `done` in the same transaction as the PostgreSQL
  chunk rows and version record. A rollback leaves `vectors_ready`.
- `mark_vectors_failed` preserves existing chunk rows; the caller decides
  whether the document is failed. Rows in `failed` are still retried while
  `attempts < INDEX_OUTBOX_MAX_ATTEMPTS`; at the limit they leave the automatic
  scan and need an operator reset.
- `reconcile_index` scans Qdrant point ids for the document, compares them with
  committed chunk ids, re-embeds missing chunks from stored text, deletes
  orphan points and retries failures with exponential backoff.
- Active `pending`/`processing` documents are skipped to avoid racing the live
  pipeline. A grace period (default 60 s) protects fresh intents.
- Qdrant set `existing_point_ids` and `delete_points` on both the real and
  in-memory indexes.

Run manually:

```bash
cd backend
python scripts/reconcile_index.py --limit 100 --grace-seconds 60
```

Or enable the Celery beat schedule with `INDEX_RECONCILE_INTERVAL_SECONDS=300`.

## 7. Configuration

| Setting | Default | Purpose | Safe rollback |
| --- | --- | --- | --- |
| `CONNECTOR_INGEST_CONCURRENCY` | 4 | documents per connector sync | 1 |
| `EMBEDDING_MAX_CONCURRENCY` | 2 | parallel embedding batches | 1 |
| `EMBEDDING_CACHE_BACKEND` | auto | memory / auto / redis | memory |
| `EMBEDDING_CACHE_TTL_SECONDS` | 604800 | Redis entry TTL | 60–7776000 |
| `EMBEDDING_CACHE_VERSION` | v1 | namespace invalidation | change value |
| `SOURCE_LOCK_ENABLED` | true | cross-process source lock | false |
| `SOURCE_LOCK_TTL_SECONDS` | 1800 | lock lifetime | 60–86400 |
| `SOURCE_LOCK_RENEW_SECONDS` | 60 | renewal interval | 5–3600, < TTL |
| `INDEX_OUTBOX_ENABLED` | true | durable index intents | false |
| `INDEX_OUTBOX_MAX_ATTEMPTS` | 5 | reconciliation retries | 1–20 |
| `INDEX_RECONCILE_BATCH_SIZE` | 25 | rows per reconcile run | 1–500 |
| `INDEX_RECONCILE_INTERVAL_SECONDS` | 0 | Celery beat cadence (0 = manual) | 0 |
| `REDIS_SOCKET_TIMEOUT_SECONDS` | 2.0 | fail-fast Redis probes | 0.1–30 |

`SOURCE_LOCK_RENEW_SECONDS` must be smaller than `SOURCE_LOCK_TTL_SECONDS`;
startup validation rejects invalid combinations.

## 8. Benchmarks

Two scripts, both JSON output:

```bash
cd backend
# orchestration only: fixed 50 ms pipeline stub
python scripts/benchmark_ingestion.py

# real stages: load/validate/parse/chunk/embed/index/persist + queue wait/e2e
python scripts/benchmark_ingestion_stages.py --items 8 --concurrency 1,2,4,8
```

The stage script reports the actual database, vector backend, embedding
provider and cache backend in `configuration`. Use a staging environment with
PostgreSQL, Qdrant and a real embedding provider for production evidence; local
SQLite/memory/hashing numbers are synthetic and must not be presented as
staging results.

### 8.1 Local synthetic: scheduler (16 items, 50 ms stub, 3 reps)

| Workers | Median s | Speedup |
| --- | --- | --- |
| 1 | 1.017 | 1.00x |
| 2 | 0.616 | 1.65x |
| 4 | 0.333 | 3.05x |
| 8 | 0.279 | 3.65x |

### 8.2 Local synthetic: embedding batches (16 texts, hashing)

| Workers | Median s | Speedup |
| --- | --- | --- |
| 1 | 0.082 | 1.00x |
| 2 | 0.043 | 1.91x |
| 4 | 0.023 | 3.57x |
| 8 | 0.024 | 3.42x |

### 8.3 Local synthetic: pipeline stages (8 documents, SQLite, memory Qdrant, hashing)

| Workers | load | parse | embed | index | persist | total | queue wait | e2e |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 3.0 ms | 4.0 ms | 1.0 ms | 17.0 ms | 2.0 ms | 40.0 ms | 193.3 ms | 233.3 ms |
| 2 | 2.0 ms | 5.0 ms | 0.0 ms | 53.5 ms | 2.0 ms | 89.5 ms | 145.4 ms | 251.6 ms |
| 4 | 4.0 ms | 5.0 ms | 0.0 ms | 88.0 ms | 2.0 ms | 156.5 ms | 56.2 ms | 294.4 ms |
| 8 | 30.0 ms | 4.0 ms | 0.0 ms | 182.5 ms | 3.0 ms | 281.5 ms | 6.9 ms | 302.3 ms |

Interpretation: the shared in-memory Qdrant lock and SQLite single-writer
serialize vector/index/persist work, so local stage totals rise with worker
count even as queue wait falls. The lock is required for correctness of the
ephemeral backend; it is not present in the Qdrant production path. This is not evidence of production scaling;
PostgreSQL and Qdrant staging runs are required before claiming concurrency
gains for real provider latency.

Real-provider (Jina/OpenAI-compatible) and Qdrant/PostgreSQL staging numbers
were not available in this environment; the report does not invent them.

## 9. Verification

- `tests/test_distributed_ingestion.py`: 28 tests covering Redis cache
  validation/errors/coalescing, lock ownership/expiry, idempotent checkpoint
  writes, checkpoint success/partial behaviour, deletion markers, website
  ETag/304/404, GitHub tree/blob short-circuit, SQL cursor binding and empty
  incremental, IMAP UIDVALIDITY/UID, outbox transactionality, reconciliation
  re-embed/cleanup, Qdrant retry, embedding 429/timeout retry.
- Existing concurrency/regression suites pass.
- Full backend suite in this Windows sandbox: **173 passed, 29 setup errors**
  (all `PermissionError` from the host's pytest temp root; no assertion
  failures). CI on Linux is expected to run those 29 tests.
- Frontend suite is unchanged; run `npm test`/`npm run build` where installed.

## 10. Remaining limitations

- Redis is optional; with it disabled, locks and cache are per process.
- SQL/IMAP incremental sync cannot detect source-side deletions. Use full
  sync for authoritative cleanup.
- Website deletion is only detected for URLs already in the checkpoint and
  only when the server returns `404/410`; SPA soft-404s are undetectable.
- GitHub deletion detection is intentionally conservative: a truncated tree or
  partial content fetch never deletes.
- Outbox reconciliation re-embeds missing chunks one document at a time; a
  very large index rebuild is bounded by `INDEX_RECONCILE_BATCH_SIZE`.
- No production/staging benchmark was executed here. Do not cite local numbers
  as staging evidence.
- Redis cache hit/miss counters are per process; use Prometheus for totals.

## 11. Deployment

1. Apply migration 0016 before starting the new API/worker image.
2. Ensure `REDIS_URL` is reachable for distributed cache/locks (optional but
   recommended). The API and worker must share the same Redis database.
3. Keep `EMBEDDING_CACHE_VERSION` stable unless intentionally invalidating
   every cached vector.
4. Enable a Celery beat service or cron for `scripts/reconcile_index.py`.
5. Roll back traffic to the previous image only after the migration is
   compatible; the new nullable columns and outbox table are additive.

See `docs/DEPLOYMENT.md` for environment variables and rollback steps.