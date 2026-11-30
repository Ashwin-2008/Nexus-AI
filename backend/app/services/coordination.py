"""Cross-process coordination primitives (Redis-backed when available).

The API and Celery workers run as independent processes and instances. This
module gives them two things:

* one shared Redis client (with a short circuit breaker so an outage never
  blocks ingestion), and
* a per-source lock with a TTL, an optional renewal thread and safe
  compare-and-delete release.

When Redis is disabled or unreachable, a process-local lock registry is used.
That still serialises threads in one process (the API background-task path and
tests) and keeps behaviour correct; it simply cannot coordinate two hosts.
"""
from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from typing import Any

from app.core.config import settings

logger = logging.getLogger(__name__)

# Redis failure circuit breaker: do not retry a dead server for every item.
_BREAKER_SECONDS = 30.0
_redis_state: dict[str, Any] = {"client": None, "url": None, "down_until": 0.0}
_redis_lock = threading.Lock()


def reset_redis_state() -> None:
    """Drop the cached client (tests, URL changes, after a configuration error)."""
    with _redis_lock:
        client = _redis_state.get("client")
        _redis_state.update({"client": None, "url": None, "down_until": 0.0})
    if client is not None:
        try:
            client.close()
        except Exception:  # noqa: BLE001 - closing is best effort
            pass


def redis_client() -> Any | None:
    """Return a usable Redis client, or None when Redis is unavailable.

    Never raises: a Redis outage must degrade to memory-only behaviour instead
    of failing ingestion.
    """
    url = (getattr(settings, "redis_url", "") or "").strip()
    if not url:
        return None
    now = time.monotonic()
    with _redis_lock:
        if _redis_state.get("down_until", 0.0) > now:
            return None
        cached = _redis_state.get("client")
        if cached is not None and _redis_state.get("url") == url:
            return cached
        try:
            import redis as redis_lib
        except Exception:  # pragma: no cover - redis is a declared dependency
            _redis_state["down_until"] = now + _BREAKER_SECONDS
            return None
        try:
            client = redis_lib.Redis.from_url(
                url,
                socket_connect_timeout=float(getattr(settings, "redis_socket_timeout_seconds", 2.0)),
                socket_timeout=float(getattr(settings, "redis_socket_timeout_seconds", 2.0)),
                health_check_interval=30,
                decode_responses=True,
            )
            client.ping()
        except Exception as exc:  # noqa: BLE001 - degrade, do not raise
            logger.warning("Redis unavailable, using process-local coordination: %s", exc)
            _redis_state["down_until"] = now + _BREAKER_SECONDS
            _redis_state["client"] = None
            _redis_state["url"] = url
            return None
        _redis_state.update({"client": client, "url": url, "down_until": 0.0})
        return client


def mark_redis_down() -> None:
    with _redis_lock:
        _redis_state["down_until"] = time.monotonic() + _BREAKER_SECONDS


def mark_redis_up() -> None:
    with _redis_lock:
        _redis_state["down_until"] = 0.0


# --- process-local fallback -------------------------------------------------

_LOCAL_LOCKS: dict[str, tuple[str, float]] = {}
_LOCAL_LOCK = threading.Lock()


def _local_acquire(key: str, token: str, ttl_seconds: float) -> bool:
    now = time.monotonic()
    with _LOCAL_LOCK:
        current = _LOCAL_LOCKS.get(key)
        if current is not None and current[1] > now:
            return False
        _LOCAL_LOCKS[key] = (token, now + ttl_seconds)
        return True


def _local_renew(key: str, token: str, ttl_seconds: float) -> bool:
    now = time.monotonic()
    with _LOCAL_LOCK:
        current = _LOCAL_LOCKS.get(key)
        if current is None or current[0] != token:
            return False
        _LOCAL_LOCKS[key] = (token, now + ttl_seconds)
        return True


def _local_release(key: str, token: str) -> bool:
    with _LOCAL_LOCK:
        current = _LOCAL_LOCKS.get(key)
        if current is None or current[0] != token:
            return False
        _LOCAL_LOCKS.pop(key, None)
        return True


_RELEASE_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('del', KEYS[1])
end
return 0
"""

_RENEW_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('pexpire', KEYS[1], ARGV[2])
end
return 0
"""


class SourceLock:
    """A TTL lock owned by one token; renewal keeps long syncs exclusive."""

    def __init__(self, key: str, ttl_seconds: int | None = None, token: str | None = None) -> None:
        self.key = key
        self.ttl_seconds = max(60, int(ttl_seconds or getattr(settings, "source_lock_ttl_seconds", 1800)))
        self.token = token or uuid.uuid4().hex
        self.backend = "none"
        self.lost = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # -- lifecycle -----------------------------------------------------------
    def acquire(self, wait_seconds: float = 0.0) -> bool:
        client = redis_client()
        deadline = time.monotonic() + max(0.0, wait_seconds)
        while True:
            if client is not None:
                try:
                    if client.set(self.key, self.token, nx=True, px=self.ttl_seconds * 1000):
                        self.backend = "redis"
                        return True
                    acquired = False
                except Exception as exc:  # noqa: BLE001 - fall back to local
                    logger.warning("Redis lock acquire failed, using local lock: %s", exc)
                    mark_redis_down()
                    client = None
                    continue
            else:
                acquired = _local_acquire(self.key, self.token, self.ttl_seconds)
                if acquired:
                    self.backend = "local"
                    return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.1)

    def start_renewal(self) -> None:
        if self.backend != "redis" or self._thread is not None:
            return
        interval = max(5, int(getattr(settings, "source_lock_renew_seconds", 60)))
        self._thread = threading.Thread(target=self._renew_loop, args=(interval,), daemon=True, name="source-lock-renew")
        self._thread.start()

    def _renew_loop(self, interval: int) -> None:
        while not self._stop.wait(interval):
            if not self.renew():
                self.lost = True
                logger.error("source lock %s was lost; checkpoint writes are blocked", self.key)
                return

    def renew(self) -> bool:
        if self.backend == "redis":
            client = redis_client()
            if client is None:
                return False
            try:
                result = client.eval(_RENEW_LUA, 1, self.key, self.token, self.ttl_seconds * 1000)
                return bool(result)
            except Exception as exc:  # noqa: BLE001
                logger.warning("source lock renewal failed: %s", exc)
                mark_redis_down()
                return False
        if self.backend == "local":
            return _local_renew(self.key, self.token, self.ttl_seconds)
        return False

    def release(self) -> bool:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
        if self.backend == "redis":
            client = redis_client()
            if client is None:
                return False
            try:
                return bool(client.eval(_RELEASE_LUA, 1, self.key, self.token))
            except Exception as exc:  # noqa: BLE001 - TTL will expire the lock
                logger.warning("source lock release failed: %s", exc)
                mark_redis_down()
                return False
        if self.backend == "local":
            return _local_release(self.key, self.token)
        return False


def source_lock_key(source_id: Any) -> str:
    return f"nexus:lock:source:{source_id}"


def acquire_source_lock(source_id: Any, wait_seconds: float = 0.0) -> SourceLock | None:
    lock = SourceLock(source_lock_key(source_id))
    if not getattr(settings, "source_lock_enabled", True):
        # Explicitly disabled: behave as an always-acquired no-op lock so the
        # sync path stays identical while cross-process exclusion is off.
        lock.backend = "disabled"
        return lock
    if not lock.acquire(wait_seconds=wait_seconds):
        return None
    lock.start_renewal()
    return lock


__all__ = [
    "SourceLock",
    "acquire_source_lock",
    "mark_redis_down",
    "mark_redis_up",
    "redis_client",
    "reset_redis_state",
    "source_lock_key",
]
