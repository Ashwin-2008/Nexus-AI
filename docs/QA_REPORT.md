# NEXUS AI QA Report

Last updated: 2026-11-30 (distributed ingestion milestone 2)

## Latest validation

- Backend: `cd backend; python -m pytest tests -q` — **173 passed, 29 setup errors**. Every error is `PermissionError: [WinError 5]` on the host's pytest temporary root; no test assertion failed. The same 29 fixtures are expected to run on Linux CI. Environment: SQLite, `INGESTION_USE_CELERY=false`, `STORAGE_BACKEND=local`, `VECTOR_INDEX_BACKEND=memory`, `EMBEDDING_PROVIDER=hashing`, `REDIS_URL=""`.
- Milestone 2: `tests/test_distributed_ingestion.py` adds 28 tests (25 cache/lock/checkpoint/outbox/recovery + 3 embedding recovery) covering cache, locks, incremental checkpoints, outbox and reconciliation; all passed in targeted runs.
- Frontend: `npm run type-check` and `npm run lint` passed in this milestone. `npm run build` reached Vite but failed with `Error: spawn EPERM` from esbuild in this sandbox (the host blocks child-process pipes); this is an environment failure, not a TypeScript/lint failure. The previous pass's full build passed before the sandbox restriction.
- Alembic head: `0016_distributed_ingestion`, singular; not applied to a live PostgreSQL here.
- Synthetic benchmarks: scheduler 1.017 s → 0.279 s at 1→8 workers (16 items, 50 ms stub); embedding batches 0.082 s → 0.024 s. Stage pipeline (8 docs, SQLite/memory/hashing) e2e 245.6 ms at 1 worker, 202.3 ms at 2, 291.2 ms at 4, 274.3 ms at 8; local SQLite/in-memory serialization dominates at high concurrency. No staging run.
- OpenAPI YAML parse was not rerun; no API response schema changed except the additive `deleted` field on sync jobs.

## Coverage added in this increment

### Ingestion
- Real extraction for PDF/DOCX/TXT/MD/CSV/XLSX/HTML/JSON/EML; PPTX via stdlib ZIP/XML when available.
- Validators reject unsupported extensions, executables and malformed archives.
- Dedupe by SHA-256; version records; deterministic chunk ids; re-index replaces stale vectors/rows.
- Inline text and file RAG ingestion endpoints create pollable jobs; tested end-to-end on SQLite/local storage.

### Retrieval and generation
- Hybrid dense+BM25 with RRF; document/source/version/access filters; cross-org isolation tested.
- Query understanding deterministic fallback; optional rewrite/decomposition.
- Context injection neutralization and untrusted evidence wrappers tested.
- Grounded citations map to real chunks; fabricated indices are dropped.
- Verification statuses, numeric conflict detection and disclaimer tested; insufficient evidence returns `no_evidence` with no citations.

### Integration
- Chat non-streaming and SSE use the shared pipeline; citations/verification/trace warnings persisted.
- Specialists and supervisor use `RagService`; evidence is reused across steps and merged without duplicate citations.
- New `/api/v1/rag/*` endpoints for query, streaming, retrieval diagnostics, ingestion, re-index/delete, sync, sources, status, config, health and evaluation.
- Evaluation metrics are computed from real retrieval and persisted.
- New admin endpoints (`/admin/overview|users|audit-logs`), analytics endpoint (`/analytics/overview`) and profile/password endpoints are covered by `tests/test_admin_analytics_profile.py`, including server-enforced member 403 behavior.

### Intelligence, reports and configuration surface
- Agent-generated markdown reports now persist `Report` metadata tied to their execution; `GET /intelligence/reports/{id}/download` resolves the storage key server-side and `DELETE /intelligence/reports/{id}` removes metadata plus artifact.
- `GET /system/capabilities` exposes secret-free LLM/embedding/vector/storage/worker/connector configuration to authenticated members.
- Dashboard/analytics now include persisted conversations, reports, pending approvals and active ingestion counts.
- Connector templates match the backend contracts (website `base_url`, SQL `connection_url` + encrypted credentials, REST `item_path`, GitHub `repo`, Drive OAuth refresh token, IMAP/SMTP fields).

### Frontend
- Full redesign with dark/light themes, responsive 3D glass/glow surfaces, animated landing/auth experience and live data on every internal page.
- Dashboard, chat, search, RAG, sources, documents, agents, analytics, monitoring, administration and profile all compile, lint and build.
- Former “Unavailable” dashboard/analytics/admin/monitoring slots now render real API data or explicit empty/error states.
- Chat and RAG verification, citations, evidence, timings and trace IDs are rendered without fabricating missing values.
- New email, database and reports pages, document preview/comparison, agent cancel/retry, chart-spec rendering and provider capability cards are live-wired.

## Bugs found and fixed during this pass

1. **Memory vector backend was per-construction**, so ingestion points were invisible to later queries and synchronization tests. Fixed with a process-wide dimension-keyed memory index (still test/offline only).
2. **Qdrant `delete_document` returned an operation id, not a deletion count.** It now counts before deleting and returns the real number.
3. **Semantic hit attachment passed string UUIDs into a UUID-typed SQLAlchemy column**, causing 503s after stale points existed. IDs are now parsed as UUIDs and hits without a live organization-owned document row are dropped.
4. **Numeric contradictions were marked supported** when terms matched but numbers differed. Verification now flags disjoint numbers as `conflicting_evidence` with a review-signal disclaimer.
5. **Streaming final citations lacked text**, which could break citation rendering. The final SSE payload now includes citation text while omitting duplicate evidence text.
6. **`RagService.answer_with_evidence` did not re-authorize reused evidence.** It now revalidates against live document/chunk rows before generation.
7. **Conversation memory lookup used a string conversation id against a UUID column and did not check conversation ownership.** It now parses the UUID and verifies organization/user before reading prior citations.


## Milestone 2 — distributed ingestion

### Verified by automated tests
- Redis embedding cache: valid hits, dimension mismatch, NaN/zero corruption, Redis read/write failure, duplicate-miss coalescing, layered cache stats.
- Source lock: two owners cannot acquire one source; token mismatch cannot renew; lost lock is detected; disabled mode is an always-acquired no-op; duplicate sync returns `LOCK_HELD`.
- Checkpoints: owner-token SQL guard rejects a stale job; successful sync advances; partial/failed sync keeps the old checkpoint; extra deletion markers are filtered.
- Website: ETag/Last-Modified `304` skips unchanged pages; `404` emits a deletion; page checkpoint cap is bounded.
- GitHub: unchanged tree SHA short-circuits; unchanged blob SHA skips content; truncated trees never emit deletions.
- PostgreSQL/MySQL: incremental cursor is bound, not interpolated; empty incremental result is safe; authoritative cleanup only when the full row set was returned.
- IMAP: `UIDVALIDITY` parsing from bytes, incremental UID fetch, UIDVALIDITY change triggers a full sync.
- Outbox: intent is committed before vector writes; `done` is atomic with chunk rows; Qdrant failure leaves `vectors_ready`; reconciliation re-embeds missing points, deletes orphans, skips active documents and retries. Exhausted attempts become terminal instead of being rescanned forever.
- Deletion consistency: a failed Qdrant delete aborts the document delete and keeps the old checkpoint, so the deletion marker is retried instead of leaving searchable orphans.
- Embedding provider: HTTP 429/5xx is retried with backoff; timeout is retried; exhaustion raises a clear `EmbeddingError` after the configured attempts.

### Bugs found and fixed in this milestone
1. **Transient embedding errors never retried.** The retry branch raised inside the `try`, then the `except EmbeddingError` re-raised it immediately. 429/500/502/503/504 now sleep and continue until the final attempt.
2. **Corrupt Redis cache entries were counted twice as misses.** Validation now records exactly one miss and never returns a poisoned vector.
3. **Disabled source locking returned `None`, which sync reported as `LOCK_HELD`.** It now returns an always-acquired lock with `backend="disabled"`.
4. **IMAP `UIDVALIDITY` values parsed from bytes became `None`.** The parser decodes bytes and strips quoted strings; incremental sync now works.
5. **A stale worker could persist a checkpoint after losing ownership.** Checkpoint writes now require the job id, owner token and `running` status in one UPDATE.
6. **Outbox intent could be committed after a destructive vector delete.** Intent creation now commits before delete/upsert, and `done` is written with the chunk rows.
7. **Incremental SQL cursor was interpolated into the query.** It is now a bound parameter; `authoritative` is set only when the result was not truncated.
8. **Reconciliation reported success without proving persistence.** It compares expected chunk ids with Qdrant points, re-embeds missing chunks and only then marks done.
9. **Exhausted outbox rows were rescanned forever.** `failed` rows are now selected only while `attempts < INDEX_OUTBOX_MAX_ATTEMPTS`; at the limit they need an operator reset.
10. **A failed vector delete could leave a deleted document searchable.** Vector deletion now precedes the PostgreSQL delete; failure keeps the document and leaves the sync `partial`, so it is retried.

### Synthetic evidence (not staging)
- Scheduler: 16 fixed 50 ms items, 3 reps, medians 1.017 s / 0.616 s / 0.333 s / 0.279 s at 1/2/4/8 workers.
- Embedding batches: 16 texts, medians 0.082 s / 0.043 s / 0.023 s / 0.024 s at 1/2/4/8.
- Stage pipeline: 8 docs, SQLite + memory Qdrant + hashing embeddings; SQLite writes and the in-memory index lock serialize index/persist work, so e2e does not scale monotonically. See `docs/INGESTION_PERFORMANCE.md` for the full table.
- These are orchestration/synthetic numbers. No PostgreSQL, Qdrant or real-provider staging benchmark was available.

### Not verified in this environment
- Live PostgreSQL application of migration `0016_distributed_ingestion`.
- Live Redis cache/lock across two API/worker processes, lock expiry under a killed worker, idempotency replay against a real database.
- Live Qdrant orchestration for outbox reconciliation, orphan deletion and missing-point re-embedding.
- Real-provider latency/rate limits, connector credentials and staging connector volumes.

## Not live-verified in this environment

- PostgreSQL migration execution (no live DB), Qdrant, Redis/Celery worker delivery/recovery, MinIO, live LLM/embedding providers, external IMAP/OAuth/SMTP/database connectors.
- OCR requires Tesseract (implemented; path reports unavailability when missing); optional `sentence-transformers` cross-encoder and PPTX library not installed.
- Distributed Redis cache/locks, outbox reconciliation against live Qdrant/PostgreSQL, and all real-provider staging measurements remain unverified.
- Frontend `npm run type-check` and `npm run lint` pass; the production build cannot be re-run in this sandbox because esbuild `spawn` is blocked (`EPERM`).