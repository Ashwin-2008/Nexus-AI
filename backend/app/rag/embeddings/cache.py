"""Thread-safe embedding caches.

Two tiers:

* EmbeddingCache - the bounded in-process LRU (fast, no I/O).
* LayeredEmbeddingCache - the LRU plus an optional Redis tier shared by
  every worker process, with single-flight miss coalescing.

Safe to cache because embeddings are deterministic per (provider, model,
dimension, preprocessing version, text). The cache is not a correctness
mechanism: a miss or a Redis outage only costs a provider request.
"""
from __future__ import annotations

import hashlib
import threading
import time
from collections import OrderedDict
from typing import Any, Iterable

CacheKey = tuple[str, str, int, str]


def cache_key(provider_name: str, model: str, dimensions: int, text: str) -> CacheKey:
    digest = hashlib.sha256((text or "").encode("utf-8")).hexdigest()
    return (provider_name, model, int(dimensions or 0), digest)


class EmbeddingCache:
    def __init__(self, max_entries: int = 2048) -> None:
        self.max_entries = max(0, max_entries)
        self._data: OrderedDict[CacheKey, list[float]] = OrderedDict()
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    @property
    def size(self) -> int:
        with self._lock:
            return len(self._data)

    def get(self, key: CacheKey) -> list[float] | None:
        if self.max_entries == 0:
            return None
        with self._lock:
            value = self._data.get(key)
            if value is None:
                self.misses += 1
                return None
            self._data.move_to_end(key)
            self.hits += 1
            return list(value)

    def put(self, key: CacheKey, vector: list[float]) -> None:
        if self.max_entries == 0:
            return
        with self._lock:
            self._data[key] = list(vector)
            self._data.move_to_end(key)
            while len(self._data) > self.max_entries:
                self._data.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()
            self.hits = 0
            self.misses = 0

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {"entries": len(self._data), "hits": self.hits, "misses": self.misses}


class LayeredEmbeddingCache:
    """Local LRU plus an optional best-effort distributed tier."""

    # How long a duplicate miss waits for the process that owns the miss lock.
    miss_wait_seconds = 0.75

    def __init__(self, local: EmbeddingCache, distributed: Any | None = None) -> None:
        self.local = local
        self.distributed = distributed

    @property
    def size(self) -> int:
        return self.local.size

    @property
    def hits(self) -> int:
        extra = int(getattr(self.distributed, "hits", 0) or 0)
        return self.local.hits + extra

    @property
    def misses(self) -> int:
        extra = int(getattr(self.distributed, "misses", 0) or 0)
        return self.local.misses + extra

    def get(self, key: CacheKey) -> list[float] | None:
        value = self.local.get(key)
        if value is not None:
            return value
        if self.distributed is None:
            return None
        found = self.distributed.get_many([key])
        if key in found:
            self.local.put(key, found[key])
            return list(found[key])
        return None

    def get_many(self, keys: Iterable[CacheKey]) -> dict[CacheKey, list[float]]:
        vectors: dict[CacheKey, list[float]] = {}
        pending: list[CacheKey] = []
        seen: set[CacheKey] = set()
        local_hits = 0
        for key in keys:
            if key in seen:
                continue
            seen.add(key)
            value = self.local.get(key)
            if value is not None:
                vectors[key] = value
                local_hits += 1
            else:
                pending.append(key)
        if local_hits or pending:
            try:
                from app.rag.observability.metrics import record_embedding_cache

                record_embedding_cache("local", "hit", local_hits)
                record_embedding_cache("local", "miss", len(pending))
            except Exception:  # noqa: BLE001 - metrics must never affect ingestion
                pass
        if pending and self.distributed is not None:
            found = self.distributed.get_many(pending)
            for key, vector in found.items():
                self.local.put(key, vector)
                vectors[key] = vector
        return vectors

    def put(self, key: CacheKey, vector: list[float]) -> None:
        self.local.put(key, vector)
        if self.distributed is not None:
            self.distributed.put_many([(key, vector)])

    def put_many(self, items: Iterable[tuple[CacheKey, list[float]]]) -> None:
        items = list(items)
        for key, vector in items:
            self.local.put(key, vector)
        if items and self.distributed is not None:
            self.distributed.put_many(items)

    # -- duplicate-miss coalescing ------------------------------------------
    def claim_misses(self, keys: Iterable[CacheKey]) -> tuple[dict[CacheKey, str], list[CacheKey]]:
        """Return (locks we own, keys already being computed elsewhere)."""
        owned: dict[CacheKey, str] = {}
        if self.distributed is None:
            return owned, []
        waiting: list[CacheKey] = []
        for key in keys:
            token = self.distributed.acquire_miss_lock(key)
            if token:
                owned[key] = token
            else:
                waiting.append(key)
        return owned, waiting

    def release_misses(self, owned: dict[CacheKey, str]) -> None:
        if self.distributed is None:
            return
        for key, token in owned.items():
            self.distributed.release_miss_lock(key, token)

    def wait_for_others(self, keys: list[CacheKey]) -> dict[CacheKey, list[float]]:
        """Poll briefly for vectors another worker is currently generating."""
        if not keys or self.distributed is None:
            return {}
        deadline = time.monotonic() + self.miss_wait_seconds
        found: dict[CacheKey, list[float]] = {}
        remaining = list(keys)
        while remaining and time.monotonic() < deadline:
            time.sleep(0.05)
            batch = self.distributed.get_many(remaining)
            for key, vector in batch.items():
                self.local.put(key, vector)
                found[key] = vector
            remaining = [key for key in remaining if key not in found]
        return found

    def stats(self) -> dict[str, Any]:
        result: dict[str, Any] = self.local.stats()
        if self.distributed is not None:
            result["distributed"] = self.distributed.stats()
        else:
            result["distributed"] = {"backend": "memory"}
        return result

    def clear(self, include_distributed: bool = False) -> None:
        self.local.clear()
        if include_distributed and self.distributed is not None:
            self.distributed.clear()


# One cache per (provider, model, dimensions) shared by every pipeline
# instance in this process. A per-document cache never hit across documents,
# which made repeat syncs and near-duplicate sources re-embed the same text.
_SHARED: dict[tuple[str, str, int], LayeredEmbeddingCache] = {}
_SHARED_LOCK = threading.Lock()


def get_shared_cache(
    provider_name: str,
    model: str,
    dimensions: int,
    max_entries: int = 2048,
    *,
    distributed: bool = True,
) -> LayeredEmbeddingCache:
    """Return the process-wide cache for one embedding configuration."""
    key = (provider_name or "unknown", model or "unknown", int(dimensions or 0))
    with _SHARED_LOCK:
        cache = _SHARED.get(key)
        if cache is None:
            local = EmbeddingCache(max_entries=max_entries)
            redis_cache = None
            if distributed:
                from app.rag.embeddings.distributed_cache import build_redis_cache

                redis_cache = build_redis_cache(key[0], key[1], key[2])
            cache = LayeredEmbeddingCache(local, redis_cache)
            _SHARED[key] = cache
        return cache


def clear_shared_caches(include_distributed: bool = False) -> None:
    """Drop every shared cache (tests, provider reconfiguration).

    Redis is only cleared when explicitly requested: the namespace is shared by
    every process and flushing it from a test run against a real Redis would be
    destructive.
    """
    with _SHARED_LOCK:
        caches = list(_SHARED.values())
        _SHARED.clear()
    for cache in caches:
        cache.clear(include_distributed=include_distributed)
