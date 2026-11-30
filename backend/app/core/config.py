from __future__ import annotations

import json
from typing import List, Optional

from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "NEXUS AI Backend"
    api_v1_prefix: str = "/api/v1"
    environment: str = "development"
    debug: bool = False

    # Auth / JWT (IC-003: docker-compose maps SECRET_KEY from JWT_SECRET)
    secret_key: str = Field(
        default="change-me-in-production",
        # docker-compose/.env call this JWT_SECRET; Render calls it SECRET_KEY.
        validation_alias=AliasChoices("SECRET_KEY", "JWT_SECRET"),
    )
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 60
    refresh_token_expire_days: int = 7

    # Rate limiting (application-level, slowapi). Edge limits live in nginx.
    rate_limit_enabled: bool = True
    auth_rate_limit: str = "20/minute"
    register_rate_limit: str = "5/minute"
    chat_rate_limit: str = "60/minute"
    upload_rate_limit: str = "30/minute"
    search_rate_limit: str = "120/minute"

    # API surface hardening
    # docs_enabled=None keeps /docs and /redoc on outside production and off in
    # production unless explicitly re-enabled.
    docs_enabled: Optional[bool] = None
    # When set, /metrics requires "Authorization: Bearer <token>". In production
    # an unset token closes the endpoint unless metrics_public is True.
    metrics_token: str = ""
    metrics_public: bool = False
    security_headers_enabled: bool = True
    hsts_enabled: bool = True

    # Data stores (IC-004: postgresql+psycopg driver for psycopg v3)
    database_url: str = "postgresql+psycopg://postgres:postgres@localhost:5432/nexus_ai"
    redis_url: str = "redis://localhost:6379/0"
    qdrant_url: str = "http://localhost:6333"

    # Object storage — auto|supabase|minio|local
    # auto: Supabase Storage when SUPABASE_URL + SUPABASE_SERVICE_ROLE_KEY are
    # set, else MinIO when configured, else the local filesystem.
    storage_backend: str = "auto"
    storage_root: str = "storage"

    # Supabase Storage (managed document storage; REST API v1).
    supabase_url: str = ""
    supabase_service_role_key: str = ""
    supabase_storage_bucket: str = "nexus-documents"

    # Self-hosted MinIO / S3-compatible storage (optional alternative)
    minio_endpoint: str = "localhost:9000"
    minio_access_key: str = ""
    minio_secret_key: str = ""
    minio_bucket: str = "nexus-documents"
    minio_secure: bool = False

    # Ingestion / worker
    ingestion_max_retries: int = 3
    ingestion_retry_backoff_seconds: int = 30
    ingestion_use_celery: bool = True
    # A queued/running connector sync older than this is treated as abandoned
    # (e.g. the API restarted before its background task started).
    connector_sync_stale_minutes: int = 60
    # A queued job should start within seconds (Celery or API background task).
    # Recover it quickly so a missed task cannot block retries for an hour.
    connector_sync_queued_stale_minutes: int = 5
    # Bounded parallelism for connector item ingestion. Each worker processes
    # one document (own DB session); SQLite deployments are forced to 1.
    connector_ingest_concurrency: int = 4
    agent_execution_timeout_seconds: int = 900
    agent_execution_recovery_seconds: int = 1800
    agent_max_retries: int = 3
    agent_approval_expiry_hours: int = 24

    # Chunking
    chunk_size: int = 900
    chunk_overlap: int = 150

    # --- RAG subsystem -------------------------------------------------------
    # Strategy: recursive | token | sentence | semantic | parent_child
    rag_chunk_strategy: str = "recursive"
    rag_parent_chunk_size: int = 1800
    rag_child_chunk_size: int = 450
    rag_child_overlap: int = 80
    # Retrieval: hybrid | dense | sparse
    rag_retrieval_mode: str = "hybrid"
    rag_dense_top_k: int = 12
    rag_sparse_top_k: int = 12
    rag_hybrid_top_k: int = 16
    rag_final_top_k: int = 8
    rag_min_relevance: float = 0.0
    # Reranker: heuristic | llm | cross_encoder | none | auto
    rag_reranker: str = "auto"
    llm_verification: bool = True
    # OCR for scans, screenshots and images embedded in PDF/DOCX/PPTX.
    ocr_enabled: bool = True
    ocr_language: str = "eng"
    ocr_timeout_seconds: int = 45
    ocr_min_text_chars: int = 25
    ocr_max_pages: int = 30
    ocr_tesseract_cmd: str = ""
    rag_rerank_top_k: int = 8
    rag_query_rewrite: bool = True
    rag_multi_query: bool = True
    rag_max_subqueries: int = 3
    rag_context_compression: bool = False
    rag_context_compression_max_sentences: int = 6
    rag_verification: bool = True
    # Verification thresholds are lexical-support heuristics, not probabilities.
    rag_verification_support_threshold: float = 0.55
    rag_verification_partial_threshold: float = 0.30
    rag_embedding_cache_size: int = 2048
    # Distributed embedding cache: auto (Redis when REDIS_URL is configured) |
    # memory (process-local only) | redis (require Redis, fall back with warning).
    embedding_cache_backend: str = "auto"
    embedding_cache_ttl_seconds: int = 604800
    # Bump when text preprocessing changes so cached vectors are not reused.
    embedding_cache_version: str = "v1"
    rag_query_log_enabled: bool = True
    rag_max_document_bytes: int = 25 * 1024 * 1024
    rag_rate_limit_per_minute: int = 120
    rag_memory_max_turns: int = 4
    # Fusion strategy for the retrieval legs: rrf | weighted
    rag_fusion: str = "rrf"
    # Mask PII (emails, phones, cards, SSNs) in extracted text before chunking.
    # Length-preserving so citation offsets stay valid. Off by default.
    rag_pii_redaction: bool = False

    # Embeddings: provider = openai_compatible | local | hashing
    # - openai_compatible: OpenAI-compatible /v1/embeddings endpoint.
    #   EMBEDDING_BASE_URL/EMBEDDING_API_KEY allow a provider that is separate
    #   from the chat endpoint (e.g. OpenAI embeddings + Groq chat); when empty
    #   they fall back to OPENAI_BASE_URL/OPENAI_API_KEY.
    # - local: in-process sentence-transformers model (needs requirements-embeddings.txt)
    # - hashing: deterministic non-semantic vectors; CI/test machinery only
    embedding_provider: str = "hashing"
    embedding_model: str = ""
    embedding_base_url: str = ""
    embedding_api_key: str = ""
    embedding_local_model: str = "sentence-transformers/all-MiniLM-L6-v2"
    embedding_dimensions: int = 0  # 0 = provider default
    embedding_batch_size: int = 64
    # Concurrent embedding batch requests per document (respect provider rate limits).
    embedding_max_concurrency: int = 2
    # Points per Qdrant upsert request.
    vector_upsert_batch_size: int = 256
    # Per-source distributed lock: one sync per source across all workers.
    source_lock_enabled: bool = True
    source_lock_ttl_seconds: int = 1800
    source_lock_renew_seconds: int = 60
    # Durable indexing outbox + reconciliation of PostgreSQL vs Qdrant.
    index_outbox_enabled: bool = True
    index_outbox_max_attempts: int = 5
    index_reconcile_batch_size: int = 25
    # Socket timeouts for the coordination/cache Redis client (seconds).
    redis_socket_timeout_seconds: float = 2.0
    # Explicit opt-in: accept keyword-only retrieval in production.
    allow_hashing_embeddings_in_production: bool = False

    # LLM (OpenAI-compatible; used by RAG/chat milestones)
    openai_api_key: str = ""
    openai_base_url: str = ""
    llm_model: str = ""
    # openai_compatible | extractive | auto (auto = openai_compatible when key present, else extractive)
    llm_provider: str = "auto"
    rag_context_token_budget: int = 6000
    rag_max_context_chunks: int = 8

    # Qdrant
    qdrant_api_key: str = ""
    qdrant_collection: str = "nexus_chunks"
    # qdrant = real Qdrant; memory = ephemeral in-process index (tests/offline dev only)
    vector_index_backend: str = "qdrant"
    search_top_k: int = 8

    # Upload idempotency: identical bytes in the same organization return the
    # existing document instead of re-parsing/re-embedding it.
    upload_dedupe_enabled: bool = True

    # Agents: let the configured LLM propose a plan restricted to the registry's
    # allow-listed specialists. Falls back to deterministic keyword routing.
    agent_llm_planning: bool = False

    # CORS
    cors_origins: str = "http://localhost,http://localhost:3000"

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )


    @field_validator("connector_ingest_concurrency", "embedding_max_concurrency")
    @classmethod
    def _bounded_concurrency(cls, v: int, info) -> int:  # noqa: ANN001
        if v < 1 or v > 16:
            raise ValueError(f"{info.field_name} must be between 1 and 16")
        return v

    @field_validator("vector_upsert_batch_size")
    @classmethod
    def _bounded_upsert_batch(cls, v: int) -> int:
        if v < 1 or v > 2048:
            raise ValueError("vector_upsert_batch_size must be between 1 and 2048")
        return v

    @field_validator("embedding_cache_backend")
    @classmethod
    def _cache_backend(cls, v: str) -> str:
        value = (v or "auto").strip().lower()
        if value not in {"auto", "memory", "redis"}:
            raise ValueError("embedding_cache_backend must be auto, memory or redis")
        return value

    @field_validator("embedding_cache_ttl_seconds")
    @classmethod
    def _cache_ttl(cls, v: int) -> int:
        if v < 60 or v > 90 * 24 * 3600:
            raise ValueError("embedding_cache_ttl_seconds must be between 60 and 7776000")
        return v

    @field_validator("source_lock_ttl_seconds")
    @classmethod
    def _lock_ttl(cls, v: int) -> int:
        if v < 60 or v > 86400:
            raise ValueError("source_lock_ttl_seconds must be between 60 and 86400")
        return v

    @field_validator("source_lock_renew_seconds")
    @classmethod
    def _lock_renew(cls, v: int) -> int:
        if v < 5 or v > 3600:
            raise ValueError("source_lock_renew_seconds must be between 5 and 3600")
        return v

    @field_validator("index_outbox_max_attempts")
    @classmethod
    def _outbox_attempts(cls, v: int) -> int:
        if v < 1 or v > 20:
            raise ValueError("index_outbox_max_attempts must be between 1 and 20")
        return v

    @field_validator("index_reconcile_batch_size")
    @classmethod
    def _reconcile_batch(cls, v: int) -> int:
        if v < 1 or v > 500:
            raise ValueError("index_reconcile_batch_size must be between 1 and 500")
        return v

    @field_validator("redis_socket_timeout_seconds")
    @classmethod
    def _redis_timeout(cls, v: float) -> float:
        if v < 0.1 or v > 30:
            raise ValueError("redis_socket_timeout_seconds must be between 0.1 and 30")
        return v

    @model_validator(mode="after")
    def _lock_renew_below_ttl(self):
        if self.source_lock_renew_seconds >= self.source_lock_ttl_seconds:
            raise ValueError("source_lock_renew_seconds must be smaller than source_lock_ttl_seconds")
        return self

    @field_validator(
        "debug",
        "minio_secure",
        "rag_query_rewrite",
        "rag_multi_query",
        "rag_context_compression",
        "rag_verification",
        "rag_query_log_enabled",
        "source_lock_enabled",
        "index_outbox_enabled",
        mode="before",
    )
    @classmethod
    def _coerce_bool(cls, v):
        if isinstance(v, bool):
            return v
        if isinstance(v, str):
            return v.strip().lower() in {"1", "true", "yes", "on", "debug"}
        return bool(v)

    @property
    def cors_origins_list(self) -> List[str]:
        """Parse CORS_ORIGINS tolerantly.

        Accepts a comma separated list, a JSON array, quoted entries and entries
        with a trailing slash, because every one of those has been pasted into a
        hosting dashboard at some point and silently disabled CORS.
        """
        raw = (self.cors_origins or "").strip()
        # Tolerate "CORS_ORIGINS=https://..." pasted into a dashboard value field.
        if raw.lower().startswith("cors_origins="):
            raw = raw.split("=", 1)[1].strip()
        if raw.startswith("[") and raw.endswith("]"):
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = None
            if isinstance(parsed, list):
                raw = ",".join(str(item) for item in parsed)
        origins: List[str] = []
        for item in raw.split(","):
            origin = item.strip().strip("'\"").strip().rstrip("/")
            if origin and origin not in origins:
                origins.append(origin)
        return origins


    @property
    def rag_rate_limit(self) -> str:
        return f"{self.rag_rate_limit_per_minute}/minute"

    @property
    def is_production(self) -> bool:
        return (self.environment or "").strip().lower() in {"production", "prod"}

    @property
    def docs_active(self) -> bool:
        # Interactive API docs: on by default outside production, opt-in inside.
        if self.docs_enabled is None:
            return not self.is_production
        return bool(self.docs_enabled)


    @model_validator(mode="after")
    def _production_guard(self) -> "Settings":
        # Fail fast instead of shipping a signing key that is public knowledge.
        # secret_key signs access tokens and derives the credential-encryption key.
        if not self.is_production:
            return self
        weak = {"", "change-me-in-production", "changeme", "change-me", "secret", "test-secret-key"}
        if self.secret_key.strip().lower() in weak or len(self.secret_key.strip()) < 24:
            raise ValueError(
                "SECRET_KEY (JWT_SECRET) must be a unique value of at least 24 "
                "characters when ENVIRONMENT=production."
            )
        if self.vector_index_backend == "memory":
            raise ValueError("VECTOR_INDEX_BACKEND=memory is not allowed in production")
        if self.embedding_provider == "hashing" and not self.allow_hashing_embeddings_in_production:
            raise ValueError(
                "EMBEDDING_PROVIDER=hashing produces non-semantic vectors; set a real "
                "embedding provider or ALLOW_HASHING_EMBEDDINGS_IN_PRODUCTION=true."
            )
        return self


settings = Settings()
