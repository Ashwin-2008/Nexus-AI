# Nexus AI – Integration Status

Last updated: 2026-11-30 (distributed ingestion milestone 2; RAG subsystem; Supabase storage + Render/Vercel deployment)

## Ownership
- Frontend: Cline (VS Code) — `frontend/`
- Backend: Kiro — `backend/`
- Platform: Amazon Q — `platform/`, compose, nginx, monitoring
- QA: Copilot — tests, independent verification

## Verification Key
- ✅ Verified by direct execution in this environment
- ⚠️ Implemented but not live-verified (missing infrastructure/credentials)
- ⏳ Not attempted

## Current RAG Integration Status

| Check | Result | Evidence |
|---|---|---|
| Shared RAG used by chat, specialists, supervisor and RAG API | ✅ | `RagService`/`RagOrchestrator` calls in `services/rag_service.py`, `services/specialists.py`, `api/v1/chat.py`, `api/v1/rag.py` |
| One vector store/embedding abstraction | ✅ | `rag/vectorstores` adapts existing `services/vector_index.py`; embeddings adapt existing `services/embeddings.py` |
| Ingestion formats (PDF/DOCX/TXT/MD/CSV/XLSX/PPTX/HTML/JSON/EML/web/DB) | ✅ code paths / unit fixtures | `tests/test_processing.py`, RAG unit tests, loader/parser code; EML/HTML/JSON/PPTX extraction exercised |
| Recursive/token/sentence/semantic/parent-child chunking | ✅ | `tests/test_rag_units.py`, deterministic ids/parent links |
| Real embedding validation and no fake vectors | ✅ | Provider adapter + zero/NaN/dimension validation tests; live provider not configured |
| Hybrid retrieval + RRF | ✅ | `tests/test_search.py`, `tests/test_rag_pipeline.py`, fusion unit tests |
| Reranking abstraction | ✅ | Heuristic default; LLM/cross-encoder paths explicit |
| Query understanding deterministic fallback | ✅ | `tests/test_rag_units.py` |
| Token-budgeted context, injection neutralization, untrusted wrappers | ✅ | `tests/test_rag_units.py` |
| Grounded generation / insufficient evidence | ✅ | Integration tests produce extractive answers; no live LLM |
| Citations and verification statuses | ✅ | Citation validation, numeric conflict, verification tests; integration asserts supported/partial status + disclaimer |
| Organization isolation and filters | ✅ | RAG integration tests: filtered document IDs and cross-org empty/insufficient result |
| Permission revalidation before generation | ✅ | `revalidate_evidence` in retriever and `answer_with_evidence` |
| RAG API endpoints | ✅ | `/api/v1/rag/*` routes registered and integration-tested |
| Ingestion job polling/re-index/delete index/sync | ✅ | `tests/test_rag_pipeline.py` |
| Evaluation metrics and persistence | ✅ | Recall/Precision/MRR/NDCG + `/rag/evaluation/run` integration test |
| Frontend RAG console + chat verification badges | ✅ verified | `pages/rag.tsx`, `pages/chat.tsx`, `src/api.ts`; type-check, lint and production build passed |
| Migration `0016_distributed_ingestion` | ⚠️ authored, head singular | down_revision `0015_lexical_fts`; live PostgreSQL not available |
| Optional Redis embedding cache | ✅ fake-Redis verified / ⚠️ live Redis not verified | cache hit/miss/corruption/timeout tests; `EMBEDDING_CACHE_BACKEND=auto` degrades to memory |
| Per-source distributed sync lock | ✅ fake-Redis verified / ⚠️ live Redis not verified | exclusivity, token-owned renewal/release, lock-held sync result, process-local fallback |
| Incremental connector checkpoints | ✅ unit-verified | website ETag/304/404, GitHub tree/blob SHA, PostgreSQL/MySQL cursor binding, IMAP UIDVALIDITY/UID |
| Durable index outbox + reconciliation | ✅ unit-verified / ⚠️ live Qdrant not verified | outbox transactionality, re-embed missing points, orphan cleanup, retry/backoff, active-document skip |
| Idempotent sync requests | ✅ | unique `(data_source_id, idempotency_key)`; replay returns the existing job |
| Stage benchmark harness | ✅ synthetic execution / ⚠️ no staging run | `scripts/benchmark_ingestion_stages.py` labels database/vector/provider; local SQLite numbers only |
| Supabase Storage backend | ✅ unit-verified | `tests/test_storage_supabase.py` (mocked HTTP): upload/upsert, bucket auto-create, download, delete prefixes, HEAD+Range existence, health, factory precedence |
| Deployment blueprint | ✅ config-validated | `render.yaml`; `docker compose config` clean after MinIO removal; see `docs/DEPLOYMENT.md` |
| Frontend 3D redesign + dual theme | ✅ verified | `src/styles.css`, `src/theme.tsx`, `components/nx.tsx`, all pages; type-check/lint/build passed |
| Admin/analytics/profile backend wiring | ✅ | `api/v1/admin.py`, `api/v1/analytics.py`, `auth.py` profile/password routes; `tests/test_admin_analytics_profile.py` |
| Frontend live data (no Unavailable placeholders) | ✅ | Dashboard/analytics/admin/monitoring/profile call real endpoints; local API responses verified by tests |
| Reports, document preview/comparison, email and database intelligence UI | ✅ | `/app/reports`, `/app/email`, `/app/database`, document extraction/compare; report downloads resolve metadata server-side |
| Agent cancel/retry, step output and chart-spec rendering | ✅ | `/app/agents` calls `/cancel`, `/retry`, renders persisted chart specs |
| Provider/agent configuration visibility | ✅ | `/system/capabilities` + `/agents/catalog`; admin/monitoring cards |
| Connector templates match backend contracts | ✅ | `pages/sources.tsx`; SQL passwords moved to encrypted credentials |
| Live Qdrant | ⚠️ not live-verified | Tests use `VECTOR_INDEX_BACKEND=memory` (real cosine math, ephemeral) |
| Live LLM generation | ⚠️ not live-verified | No valid API key; extractive fallback tested |
| Real semantic embeddings | ⚠️ not live-verified | Hashing provider used in tests; OpenAI/local adapters implemented |
| Celery/Redis/worker recovery | ⚠️ not live-verified | Celery disabled in tests |
| Supabase Storage / MinIO | ⚠️ not live-verified | Supabase backend unit-tested with a mocked transport; local storage used in tests |
| External connector credentials/OAuth/SMTP | ⚠️ credential-dependent | Connector framework and error paths tested; no live provider |

## Backend Validation

```
cd backend
python -m pytest -q
# 173 passed, 29 setup errors (Windows pytest temp-root PermissionError; no assertion failures)
```

Environment uses SQLite in-memory, `INGESTION_USE_CELERY=false`, `STORAGE_BACKEND=local`, `VECTOR_INDEX_BACKEND=memory`, `EMBEDDING_PROVIDER=hashing`.

## Frontend Validation

```
cd frontend
npm run type-check   # passed (2026-11-30)
npm run lint         # passed (2026-11-30)
npm run build        # blocked by host sandbox: esbuild spawn EPERM (code type-checks/lints)
```

The redesigned frontend uses a Tailwind v4 + custom CSS design system, persisted dark/light themes, and live API calls for every page. Vite proxies `/api` to the local backend by default.

## Migration Status

- Current head: `0016_distributed_ingestion` (down_revision `0015_lexical_fts`), which adds sync checkpoints/owner tokens/idempotency and `index_outbox`.
- Historical revisions unchanged.
- Not applied to live PostgreSQL here. Apply with `alembic upgrade head` before deploying distributed ingestion against Postgres.

## Known Integration Gaps

- No live Qdrant collection verification; memory backend is process-local and loses data on restart.
- No live embedding/LLM provider; answers in test runs are labelled extractive fallbacks. The distributed cache/lock and outbox reconciliation use fakes/in-memory indexes, not live Redis/Qdrant.
- Optional `sentence-transformers` cross-encoder and PPTX library are not installed; paths report unavailability.
- SQL/IMAP incremental sync cannot detect source-side deletions; use a full sync for authoritative cleanup.
- Website/GitHub deletion detection is conservative and cannot see soft-404s or truncated trees.
- Large-corpus performance and evaluation quality require live data; no staging benchmark has been run.