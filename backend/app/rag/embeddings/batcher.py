"""Batched embedding with cache reuse and duplicate-miss coalescing.

If the provider rejects a batch (e.g. provider input-size limit), the batch is
split in half and retried once per half. Provider-level retries/backoff remain
in app.services.embeddings.

With the layered cache, a miss is claimed with a short Redis lock so two
workers embedding the same document do not both call the provider. A duplicate
waits briefly for the owner's result, then proceeds normally if the owner died
or is slow: coalescing is an optimization, never a dependency.
"""
from __future__ import annotations

from typing import Any, Iterable

from app.rag.embeddings.cache import CacheKey, EmbeddingCache, cache_key
from app.rag.exceptions import EmbeddingUnavailableError


def _batch_embed(provider: Any, texts: list[str]) -> list[list[float]]:
    try:
        return provider.embed(texts)
    except Exception as exc:  # noqa: BLE001
        if len(texts) > 1:
            midpoint = len(texts) // 2
            return _batch_embed(provider, texts[:midpoint]) + _batch_embed(provider, texts[midpoint:])
        raise EmbeddingUnavailableError(f"embedding provider rejected input: {exc}") from exc


def _cache_get_many(cache: Any, keys: list[CacheKey]) -> dict[CacheKey, list[float]]:
    if cache is None:
        return {}
    getter = getattr(cache, "get_many", None)
    if getter is not None:
        return dict(getter(keys))
    found: dict[CacheKey, list[float]] = {}
    for key in keys:
        value = cache.get(key)
        if value is not None:
            found[key] = value
    return found


def _cache_put_many(cache: Any, items: Iterable[tuple[CacheKey, list[float]]]) -> None:
    if cache is None:
        return
    items = list(items)
    putter = getattr(cache, "put_many", None)
    if putter is not None:
        putter(items)
        return
    for key, vector in items:
        cache.put(key, vector)


def embed_batched(
    provider: Any,
    texts: list[str],
    *,
    cache: EmbeddingCache | Any | None = None,
    batch_size: int = 64,
    max_workers: int = 1,
) -> list[list[float]]:
    if not texts:
        return []
    name = getattr(provider, "name", "unknown")
    model = getattr(provider, "model", name)
    dimensions = int(getattr(provider, "dimensions", 0) or 0)

    keys = [cache_key(name, model, dimensions, text) for text in texts]
    cached = _cache_get_many(cache, list(dict.fromkeys(keys)))
    vectors: list[list[float] | None] = [cached.get(key) for key in keys]

    # Unique text keys still missing, preserving first-seen order.
    missing: dict[CacheKey, str] = {}
    key_indices: dict[CacheKey, list[int]] = {}
    for index, (text, key) in enumerate(zip(texts, keys)):
        key_indices.setdefault(key, []).append(index)
        if vectors[index] is None and key not in missing:
            missing[key] = text

    owned: dict[CacheKey, str] = {}
    if missing and cache is not None and hasattr(cache, "claim_misses"):
        owned, waiting = cache.claim_misses(list(missing.keys()))
        if waiting:
            waited = cache.wait_for_others(waiting)
            for key, vector in waited.items():
                for index in key_indices.get(key, []):
                    vectors[index] = list(vector)
                missing.pop(key, None)

    pending = [(key, text) for key, text in missing.items()]
    size = max(1, int(batch_size))
    windows = [pending[start : start + size] for start in range(0, len(pending), size)]
    workers = max(1, min(16, int(max_workers or 1)))
    try:
        results_by_window: list[list[list[float]]] = []
        if workers == 1 or len(windows) <= 1:
            # Sequential unless the caller has measured headroom for more.
            for window in windows:
                results_by_window.append(_batch_embed(provider, [text for _key, text in window]))
        else:
            from concurrent.futures import ThreadPoolExecutor

            # Order is preserved by collecting futures in submission order.
            with ThreadPoolExecutor(max_workers=min(workers, len(windows))) as pool:
                futures = [
                    pool.submit(_batch_embed, provider, [text for _key, text in window])
                    for window in windows
                ]
                try:
                    for future in futures:
                        results_by_window.append(future.result())
                except Exception:
                    for future in futures:
                        future.cancel()
                    raise
    finally:
        if owned and cache is not None:
            cache.release_misses(owned)

    fresh: list[tuple[CacheKey, list[float]]] = []
    for window, results in zip(windows, results_by_window):
        if len(results) != len(window):
            raise EmbeddingUnavailableError(
                f"embedding provider returned {len(results)} vectors for {len(window)} inputs"
            )
        for (key, _text), vector in zip(window, results):
            value = list(vector)
            fresh.append((key, value))
            for index in key_indices.get(key, []):
                vectors[index] = list(value)
    _cache_put_many(cache, fresh)

    missing_indices = [index for index, vector in enumerate(vectors) if vector is None]
    if missing_indices:
        raise EmbeddingUnavailableError(
            f"embedding provider returned no vectors for {len(missing_indices)} inputs"
        )
    return [vector for vector in vectors if vector is not None]  # type: ignore[misc]
