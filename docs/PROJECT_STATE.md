# Nexus AI – Project State

Last updated: 2026-11-30
Updated by: RAG implementation pass; hardening pass; ingestion/synchronization performance pass; distributed ingestion milestone 2

## Overall Status

The modular RAG subsystem is implemented and wired through the existing backend. Upload, connectors, chat, specialists, supervisor executions and the main chat API all use the same retrieval/generation path in `backend/app/rag`. No second agent framework, vector database, embedding provider, or retrieval implementation was added.

Validation in this environment (no live Docker/Postgres/Qdrant, no valid LLM/embedding API key):
- Backend suite: **173 passed, 29 setup errors** (SQLite, `VECTOR_INDEX_BACKEND=memory`, `EMBEDDING_PROVIDER=hashing`, Celery disabled). All 29 errors are `PermissionError` on pytest temporary roots, an artifact of this machine's sandbox; no assertion failed. 28 tests were added in milestone 2 (`tests/test_distributed_ingestion.py`); the rest of the existing suite passes.
- Synthetic benchmarks only: scheduler and stage-level timings from `scripts/benchmark_ingestion*.py` on SQLite, memory Qdrant and hashing embeddings. No staging benchmark was run; local numbers are labelled synthetic in `docs/INGESTION_PERFORMANCE.md`.
- Live checks against the owner's Supabase project and Qdrant Cloud from the prior pass: storage bucket auto-create, upload/download/delete and Qdrant collection create/upsert/search/delete all succeeded. PostgreSQL and Redis ports are blocked from this machine, so those were validated by URL parsing and fakes only.
- Frontend: `npm run type-check` and `npm run lint` passed in this milestone; `npm run build` was blocked by `spawn EPERM` from esbuild under the host sandbox (not a code error). No frontend files changed; the prior full build result stands.
- Alembic: single head `0016_distributed_ingestion`; migration chain validated by revision metadata, **not applied to a live PostgreSQL instance** in this environment.
- Live distributed Redis cache/locks, live Qdrant reconciliation, real semantic embeddings and external connectors were **not live-verified**.

## Deployment Topology

Production targets Supabase (PostgreSQL + document storage), Render (FastAPI + Celery worker), Vercel (frontend), Upstash (Redis) and Grafana Cloud (monitoring); Qdrant Cloud supplies the vector index. Full instructions and the environment-variable tables are in `docs/DEPLOYMENT.md`, and `render.yaml` is the blueprint. `backend/app/services/storage.py` gained a `supabase` backend (Storage REST API, service-role key, auto-created private bucket); `STORAGE_BACKEND=auto` prefers Supabase, then MinIO, then local disk, and each document records the backend that stored it.

## Implemented RAG Capabilities

### Ingestion
- Sources: uploads, inline RAG text/file API, connectors (website, GitHub, REST, Postgres/MySQL records, Google Drive, IMAP email) and database records through the existing connector framework.
- Formats: PDF, DOCX, TXT, MD, CSV, XLSX, PPTX, HTML, JSON, EML. OCR runs through Tesseract for scanned PDF pages and embedded images (`app/rag/parsing/ocr.py`); when the binary is missing the pipeline reports OCR as unavailable instead of indexing empty text.
- Stages: load → validate (extension allow-list, size, magic bytes, archive bomb checks) → parse/layout/table extraction → normalize with span remapping → metadata extraction → duplicate detection/content hash → versioning → chunk → embed → vector upsert → chunk rows → version record.
- Chunking: recursive, token, sentence, semantic (documented lexical-cohesion heuristic), parent-child. Deterministic UUIDv5 chunk ids, provenance, content hashes and token counts.
- Embeddings: real provider adapters (OpenAI-compatible, local sentence-transformers if installed, deterministic hashing for tests/offline only) with zero/NaN/dimension validation. Hashing vectors are labelled as non-semantic.
- Versioning/dedupe: SHA-256 content hashes, `document_versions`, duplicate-of warnings, stale vector/row replacement on re-index.

### Retrieval
- Query understanding: intent, entities, date constraints, multi-part detection, specialist hints; deterministic fallback; optional validated LLM rewrite/decomposition.
- Dense + BM25 lexical retrieval, Reciprocal Rank Fusion, explicit degradation when a leg is unavailable.
- Filters: organization, document-level access scope, document IDs, source IDs/types, document version.
- Re-authorization of every fused candidate against live document/chunk rows before generation.
- Reranking: heuristic default, optional LLM and optional cross-encoder with explicit unavailability.
- Parent-child expansion and optional neighbouring context.
- Token-budgeted context builder with deduplication, verbatim extractive compression, prompt-injection neutralization, untrusted-evidence delimiters and citation indexing.

### Generation, Citations, Verification
- Grounded generation reusing the existing LLM abstraction; deterministic labelled extractive fallback; explicit `no_evidence` response when evidence is insufficient.
- Central citation resolver with organization/document validation and fabricated-index rejection.
- Claim-level verification with transparent statuses: `supported`, `partially_supported`, `unsupported`, `conflicting_evidence`, `insufficient_evidence`, plus numeric/polarity conflict signals and a non-certainty disclaimer.

### Shared Integration
- `app/services/rag_service.py` is now a compatibility façade over `app/rag`; chat and specialists use it.
- Chat (non-streaming and SSE) persists citations, verification, trace id, warnings, retrieval mode and timings.
- Specialist handlers (retrieval, document, research, database documentation lookup, verification, report, workflow, email where authorized) call the shared RAG service. Evidence from an earlier supervisor step is reused instead of retrieving twice.
- Supervisor merges/deduplicates citations and evidence and exposes verification status.
- New `/api/v1/rag/*` endpoints extend the API without replacing existing `/documents`, `/search` or `/chat` routes.
- Frontend RAG console (`/app/rag`) provides querying, filters, verification display, text ingestion, index re-index/deletion and status; admins also get evaluation runs, resolved configuration and index-health cards. Chat displays verification badges and the configured retrieval mode.

### Frontend Experience (3D redesign)
- Design system in `frontend/src/styles.css`: dark/light themes with persisted preference, animated aurora/grid atmosphere, glass cards, glow accents, 3D orbital visuals, responsive shell and reduced-motion support.
- Every page redesigned: landing/auth (login, register, recovery guidance), dashboard, chat, search, RAG console, sources, documents, agents, analytics, monitoring, administration, profile.
- Live wiring replaces prior “Unavailable” placeholders: dashboard/analytics use `/analytics/overview`, administration uses `/admin/overview|users|audit-logs` plus `/system/capabilities` and `/agents/catalog`, profile uses `PATCH /auth/me` and `POST /auth/change-password`, monitoring uses real health/index/connector/provider state.
- Added `/app/reports` (persisted artifacts, authenticated download, delete), `/app/email` (IMAP search, approval-gated SMTP drafts), `/app/database` (schema discovery, SQL generation/validation/execution, result tables/charts), document extraction preview/comparison, agent cancel/retry and chart-spec rendering.
- `frontend/src/theme.tsx` provides the theme provider; `frontend/components/nx.tsx` supplies shared badges, stats, modals, page headers and formatting helpers.
- Vite dev server proxies `/api` to `http://127.0.0.1:8000` so the default `/api/v1` base works without an environment variable; `VITE_API_BASE_URL` still overrides it.

### Observability and Evaluation
- Trace ids, structured RAG events, Prometheus counters/histograms, secret redaction, and bounded query telemetry (`rag_query_logs`).
- Evaluation framework: Recall@K, Precision@K, MRR, NDCG@K; optional generation metrics derived from real verification; persisted runs (`rag_evaluation_runs`) and lintable JSONL fixtures.


### Hardening and operations (this release)
- Shared slowapi limiter (`app/core/ratelimit.py`): register 5/min, auth 20/min, chat 60/min, upload 30/min, search 120/min, RAG 120/min; disabled only with `RATE_LIMIT_ENABLED=false`.
- `/metrics` requires `Authorization: Bearer $METRICS_TOKEN` in production (404 without a configured token unless `METRICS_PUBLIC=true`).
- Interactive docs and OpenAPI are off in production unless `DOCS_ENABLED=true`; CORS is an explicit allow-list; security headers (nosniff, frame-deny, Referrer-Policy, Permissions-Policy, COOP, CSP) and HSTS are emitted by `SecurityHeadersMiddleware`.
- `Settings` production guard rejects a default/short `SECRET_KEY`, `VECTOR_INDEX_BACKEND=memory`, and `EMBEDDING_PROVIDER=hashing` unless `ALLOW_HASHING_EMBEDDINGS_IN_PRODUCTION=true`.
- Uploads are content-scanned (executable magic bytes, EICAR signature, macro-enabled OOXML) and deduplicated by SHA-256 with `X-Nexus-Duplicate-Of`.
- Optional length-preserving PII masking (`RAG_PII_REDACTION=true`) before chunking, so citation offsets remain valid.
- Agent planning: deterministic keyword routing (redundant branch fixed) plus optional `AGENT_LLM_PLANNING` refinement constrained to the deterministic allow-list.
- Prometheus alert rules (`platform/monitoring/prometheus/rules/nexus.yml`) for provider errors, unsupported-answer rate, retrieval/ingestion latency, API down and traffic loss.
- CI now blocks on backend tests and frontend type-check/lint/build, validates migrations against PostgreSQL, and treats ruff/mypy as advisory instead of silently passing.
- Backup/restore runbook with RPO/RTO, PITR, Qdrant snapshots and the reindex-from-PostgreSQL recovery path: `docs/BACKUP_RESTORE.md`.

### Ingestion and synchronization performance (this pass)
- Connector items are ingested through a bounded thread pool (`CONNECTOR_INGEST_CONCURRENCY`, default 4, 1-16) with at most `workers * 2` documents in flight; SQLite is forced to serial. Counters use atomic increments and each worker owns its session. Details and measured scheduler numbers: `docs/INGESTION_PERFORMANCE.md`.
- The embedding cache is shared process-wide per provider/model/dimensions, so identical chunk text is embedded once across documents and syncs (`RAG_EMBEDDING_CACHE_SIZE`, `cache_hits` exposed in provider info).
- Embedding batches run concurrently while preserving input order (`EMBEDDING_MAX_CONCURRENCY`, default 2); Qdrant upserts are sliced (`VECTOR_UPSERT_BATCH_SIZE`, default 256).
- Celery routes connector syncs to a separate `connectors` queue; the worker consumes `ingestion,connectors,agents,default`.
- Incremental sync: `ConnectorContext.since_iso` is populated from `last_synced_at`; REST (opt-in `incremental_param`) and Google Drive (`modifiedTime`, now paginated) honour it. Website, GitHub, SQL and IMAP connectors still full-fetch and are documented as such.
- Connector failures carry stable error classes (`classify_connector_error`), stored as `external_id: [CODE] Type: message`.
- No retrieval, chunking, citation, permission or dedupe semantics changed; concurrency 1 restores the old sequential path.

### Distributed ingestion optimization (milestone 2)
- **Distributed embedding cache** (`app/rag/embeddings/distributed_cache.py`, `cache.py`): optional Redis tier under `nexus:emb:{version}:{provider}:{model}:{dims}:{sha256(text)}`, with dimension/finite/non-zero validation, TTL, duplicate-miss coalescing and 0.75 s cross-process wait. `EMBEDDING_CACHE_BACKEND=auto` uses Redis only when `REDIS_URL` is set and reachable; corruption or an outage is a miss, never a poisoned vector. Provider retries now actually retry 429/5xx/timeouts with backoff.
- **Per-source coordination** (`app/services/coordination.py`): Redis `SET NX PX` lock with token-owned renewal/release, a 30 s circuit breaker and process-local fallback; `SOURCE_LOCK_ENABLED=false` is an always-acquired no-op. `ConnectorSyncJob.owner_token` and an atomic `queued -> running` claim prevent a stale worker from overwriting checkpoints; `Idempotency-Key` makes sync POSTs replay-safe.
- **Incremental sync**: website ETag/Last-Modified with `304` handling and explicit `404/410` deletion markers; GitHub tree-SHA short-circuit plus per-blob SHA skips and conservative deletion detection; PostgreSQL/MySQL incremental-column cursors with bound parameters and authoritative-only-when-complete cleanup; IMAP `UIDVALIDITY` + UID cursors with full-sync reset. Checkpoints are size-capped, corruption-safe and advance only on a fully `succeeded` sync.
- **Durable outbox** (`index_outbox`, migration `0016`): intent committed before destructive vector writes; `vectors_ready -> done` only in the same transaction as PostgreSQL chunk rows. `reconcile_index` re-embeds missing points from committed chunks, deletes orphans, skips active documents and retries with backoff. Manual CLI and optional Celery beat schedule are wired.
- **Benchmarks**: `scripts/benchmark_ingestion.py` measures scheduler/embedding-batch scaling (synthetic); `scripts/benchmark_ingestion_stages.py` measures load/validate/parse/chunk/embed/index/persist plus queue wait and e2e at concurrency 1/2/4/8 and labels the actual database/vector/provider. No staging claim is made.
- **Failure tests**: 28 tests in `tests/test_distributed_ingestion.py` cover cache validation/outage/coalescing, lock ownership/expiry, checkpoint owner guards, website/GitHub deletion markers, SQL/IMAP cursors, outbox transactionality, Qdrant outage/retry, terminal attempt exhaustion, deletion safety, reconciliation and embedding 429/timeout exhaustion.
- Rollback is configuration-only: `CONNECTOR_INGEST_CONCURRENCY=1`, `EMBEDDING_MAX_CONCURRENCY=1`, `EMBEDDING_CACHE_BACKEND=memory`, `SOURCE_LOCK_ENABLED=false`, `INDEX_OUTBOX_ENABLED=false`. No retrieval/chunking/citation semantics changed.

## Migrations
- `0014_rag_metadata` adds document hash/source/version/access scope, chunk headings/parent/hash/tokens/strategy/version/scope, and `document_versions`, `rag_query_logs`, `rag_evaluation_runs`.
- `0015_lexical_fts` adds a GIN expression index on `to_tsvector('english', text)` plus `(organization_id, document_id)` on `document_chunks`, backing the PostgreSQL full-text lexical retriever.
- `0016_distributed_ingestion` adds `data_sources.sync_checkpoint`, sync-job owner/idempotency/deleted columns, the unique `(data_source_id, idempotency_key)` constraint and the `index_outbox` table with status/availability indexes. Down revision: `0015_lexical_fts`.
- Historical migrations were not modified.

## Known Limitations / Honest Blockers
- No live PostgreSQL/Qdrant in this environment; vector behaviour was verified with the process-local cosine backend and real embedding-provider adapters were exercised only for the deterministic hashing provider.
- No valid live LLM/embedding key; generated answers in tests are extractive fallbacks, not live LLM output.
- OCR is implemented for scanned PDFs and embedded document images via Tesseract (`OCR_ENABLED`, `OCR_LANGUAGE`, `OCR_TESSERACT_CMD`, page/image limits). Without Tesseract the parser emits explicit OCR-unavailable warnings rather than failing silently.
- Semantic chunking and verification are deterministic lexical heuristics, not trained models; verification is a review signal, not certainty.
- Celery/Redis worker paths, MinIO, live connector credentials and OAuth/SMTP remain environment-dependent follow-ups.
- Redis is optional: without a shared `REDIS_URL`, the embedding cache and source locks are per process and cannot prevent cross-instance duplication.
- SQL and IMAP incremental sync cannot prove a source-side deletion; they never delete from an incremental result. Website/GitHub deletion detection is best-effort (soft-404s, truncated trees and API gaps are undetectable).
- The outbox reconciler was exercised with fakes and an in-memory vector index, not against live Qdrant/PostgreSQL. Its re-embedding path uses stored chunk rows and is not a full disaster-recovery rebuild.
- Stage benchmarks were run on SQLite/memory Qdrant/hashing embeddings; the local totals rise with concurrency because SQLite and the locked in-memory index serialize writes. These are not production scaling measurements.
- On PostgreSQL the lexical path uses `to_tsvector`/`plainto_tsquery` with GIN (`0015_lexical_fts`); on SQLite/tests it falls back to the BM25 implementation capped at 5,000 rows.
- Python is 3.14 in this environment; optional `sentence-transformers`/`pptx` libraries are not installed, so the corresponding paths report unavailability instead of pretending to work.

## Next Actions
1. Apply `0016_distributed_ingestion` to a live PostgreSQL, start API + worker with a shared Redis, and run ingestion/retrieval against live Qdrant.
2. Configure a real embedding provider and LLM key; run generation evaluation with `generate=true`.
3. Verify Celery worker recovery/duplicate delivery and connector credentials end-to-end.
4. Rehearse `docs/BACKUP_RESTORE.md` (dump → restore → reindex) in staging and record the drill.
5. Expand evaluation datasets with organization-specific gold evidence.
6. Run `scripts/benchmark_ingestion_stages.py` on staging with PostgreSQL, Qdrant and a real embedding provider at concurrency 1/2/4/8; record fetch/queue/stage latency and tune `CONNECTOR_INGEST_CONCURRENCY` / `EMBEDDING_MAX_CONCURRENCY` from that evidence.
7. Exercise two workers, one source, a killed worker and a forced Qdrant outage in staging; verify `LOCK_HELD`, owner-token checkpoint protection and outbox reconciliation.
8. Add database-level row security (or a per-request role) if a second tenant ever shares the schema; current isolation is enforced in every query.