"""Optional Redis-backed embedding cache shared across worker processes.

The in-process LRU in app.rag.embeddings.cache remains the fast local tier.
This module adds a best-effort shared tier keyed by

    provider | model | dimensions | preprocessing version | sha256(text)

so a text embedded by any Celery worker or API instance is reused everywhere.
Every Redis interaction is failure-tolerant: if Redis is slow, down or
misconfigured, lookups return no entries and ingestion continues through the
provider exactly as before. Values are validated on read (length, finite
numbers, non-zero norm) so a corrupted cache entry can never become a vector.

Storage is bounded by a TTL and by the Redis instance's maxmemory policy; the
nexus:emb: prefix keeps entries easy to inspect or purge.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import uuid
from typing import Any, Iterable

from app.core.config import settings
from app.rag.embeddings.cache import CacheKey

logger = logging.getLogger(__name__)

_KEY_SAFE = re.compile(r"[^A-Za-z0-9._-]+")
_MISS_LOCK_TTL_SECONDS = 20
_warned = {"once": False}
_warn_lock = threading.Lock()


def cache_namespace(provider_name: str, model: str, dimensions: int) -> str:
    version = str(getattr(settings, "embedding_cache_version", "v1") or "v1").strip() or "v1"
    provider = _KEY_SAFE.sub("_", provider_name or "unknown")[:48]
    model_name = _KEY_SAFE.sub("_", model or "unknown")[:80]
    return f"nexus:emb:{version}:{provider}:{model_name}:{int(dimensions or 0)}"


def redis_key(namespace: str, key: CacheKey) -> str:
    # cache_key() already hashes the normalized text; keep the digest only so
    # keys stay short and never contain document content.
    return f"{namespace}:{key[3]}"


def validate_cached_vector(raw: Any, dimensions: int) -> list[float] | None:
    """Return a usable vector or None. Never raise on a corrupt entry."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:  # noqa: BLE001 - corrupt cache value
            return None
    if not isinstance(raw, (list, tuple)) or not raw:
        return None
    if dimensions and len(raw) != int(dimensions):
        return None
    values: list[float] = []
    for value in raw:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        number = float(value)
        if not math.isfinite(number):
            return None
        values.append(number)
    if not any(values):
        return None
    return values


class RedisEmbeddingCache:
    """Best-effort shared cache. All methods swallow Redis errors."""

    def __init__(self, client: Any, namespace: str, ttl_seconds: int | None = None) -> None:
        self.client = client
        self.namespace = namespace
        self.ttl_seconds = max(60, int(ttl_seconds or getattr(settings, "embedding_cache_ttl_seconds", 604800)))
        self.hits = 0
        self.misses = 0
        self.errors = 0
        self._lock = threading.Lock()

    # -- read/write ----------------------------------------------------------
    def get_many(self, keys: Iterable[CacheKey]) -> dict[CacheKey, list[float]]:
        keys = list(keys)
        if not keys:
            return {}
        from app.services.coordination import mark_redis_down

        dimensions = int(keys[0][2] or 0)
        try:
            values = self.client.mget([redis_key(self.namespace, key) for key in keys])
        except Exception as exc:  # noqa: BLE001 - cache failure is not ingestion failure
            self._error("read", exc, mark_redis_down)
            return {}
        found: dict[CacheKey, list[float]] = {}
        for key, raw in zip(keys, values):
            vector = validate_cached_vector(raw, dimensions) if raw is not None else None
            if vector is None:
                # Corrupted/legacy value: counted as a miss, never returned.
                continue
            found[key] = vector
        with self._lock:
            self.hits += len(found)
            self.misses += len(keys) - len(found)
        try:
            from app.rag.observability.metrics import record_embedding_cache

            record_embedding_cache("redis", "hit", len(found))
            record_embedding_cache("redis", "miss", len(keys) - len(found))
        except Exception:  # noqa: BLE001 - metrics must never affect ingestion
            pass
        return found

    def put_many(self, items: Iterable[tuple[CacheKey, list[float]]]) -> None:
        items = list(items)
        if not items:
            return
        from app.services.coordination import mark_redis_down

        try:
            pipe = self.client.pipeline(transaction=False)
            for key, vector in items:
                if validate_cached_vector(vector, int(key[2] or 0)) is None:
                    continue
                pipe.set(
                    redis_key(self.namespace, key),
                    json.dumps([float(value) for value in vector], separators=(",", ":")),
                    ex=self.ttl_seconds,
                )
            pipe.execute()
        except Exception as exc:  # noqa: BLE001
            self._error("write", exc, mark_redis_down)

    def clear(self) -> None:
        """Delete this namespace's keys (bounded SCAN, never FLUSHDB)."""
        try:
            batch: list[str] = []
            for key in self.client.scan_iter(match=self.namespace + ":*", count=500):
                batch.append(key)
                if len(batch) >= 500:
                    self.client.delete(*batch)
                    batch.clear()
            if batch:
                self.client.delete(*batch)
        except Exception as exc:  # noqa: BLE001
            self._error("clear", exc, None)

    # -- miss coalescing -----------------------------------------------------
    def acquire_miss_lock(self, key: CacheKey) -> str | None:
        """Reserve one duplicate-miss slot; None means another process owns it."""
        from app.services.coordination import mark_redis_down

        token = uuid.uuid4().hex
        try:
            ok = self.client.set(
                redis_key(self.namespace, key) + ":lock",
                token,
                nx=True,
                px=_MISS_LOCK_TTL_SECONDS * 1000,
            )
            return token if ok else None
        except Exception as exc:  # noqa: BLE001
            self._error("lock", exc, mark_redis_down)
            return None

    def release_miss_lock(self, key: CacheKey, token: str | None) -> None:
        if not token:
            return
        try:
            self.client.eval(
                "if redis.call('get', KEYS[1]) == ARGV[1] then "
                "return redis.call('del', KEYS[1]) end return 0",
                1,
                redis_key(self.namespace, key) + ":lock",
                token,
            )
        except Exception as exc:  # noqa: BLE001 - TTL cleans it up
            self._error("unlock", exc, None)

    # -- introspection -------------------------------------------------------
    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "backend": "redis",
                "hits": self.hits,
                "misses": self.misses,
                "errors": self.errors,
                "ttl_seconds": self.ttl_seconds,
                "namespace": self.namespace,
            }

    def _error(self, operation: str, exc: BaseException, on_error: Any) -> None:
        with self._lock:
            self.errors += 1
        try:
            from app.rag.observability.metrics import record_embedding_cache

            record_embedding_cache("redis", "error")
        except Exception:  # noqa: BLE001
            pass
        logger.warning("embedding cache %s failed: %s", operation, exc)
        if on_error is not None:
            try:
                on_error()
            except Exception:  # noqa: BLE001
                pass


def build_redis_cache(provider_name: str, model: str, dimensions: int) -> RedisEmbeddingCache | None:
    """Return a shared cache when configured and reachable, else None."""
    backend = str(getattr(settings, "embedding_cache_backend", "auto") or "auto").lower()
    if backend == "memory":
        return None
    if backend == "auto" and not os.getenv("REDIS_URL"):
        # Default deployment (compose/Render) sets REDIS_URL explicitly. Without
        # it, do not turn every local run into a Redis connection attempt.
        return None
    from app.services.coordination import redis_client

    client = redis_client()
    if client is None:
        with _warn_lock:
            if not _warned["once"]:
                _warned["once"] = True
                logger.warning(
                    "embedding cache backend=%s but Redis is unavailable; "
                    "using the in-process cache only (ingestion is unaffected)",
                    backend,
                )
        return None
    return RedisEmbeddingCache(
        client,
        cache_namespace(provider_name, model, dimensions),
        ttl_seconds=getattr(settings, "embedding_cache_ttl_seconds", 604800),
    )


__all__ = [
    "RedisEmbeddingCache",
    "build_redis_cache",
    "cache_namespace",
    "redis_key",
    "validate_cached_vector",
]
