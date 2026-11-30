"""Shared slowapi limiter and a decorator that is a no-op when disabled.

Endpoints opt in with ``@rate_limit(settings.<x>_rate_limit)``. Keeping one
limiter instance matters: slowapi looks it up on ``app.state`` at request time,
so a second instance would silently enforce nothing.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from app.core.config import settings

logger = logging.getLogger(__name__)

try:  # pragma: no cover - slowapi is a declared dependency
    from slowapi import Limiter
    from slowapi.util import get_remote_address
except Exception:  # pragma: no cover
    Limiter = None  # type: ignore[assignment]
    get_remote_address = None  # type: ignore[assignment]

limiter = None
if settings.rate_limit_enabled and Limiter is not None:
    limiter = Limiter(key_func=get_remote_address, default_limits=[])


def rate_limit(spec: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Apply a slowapi limit, or return the endpoint unchanged when disabled."""

    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        if limiter is None:
            return func
        return limiter.limit(spec)(func)

    return decorator
