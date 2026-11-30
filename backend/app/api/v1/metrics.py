from __future__ import annotations

import hmac

from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, generate_latest

from app.core.config import settings

router = APIRouter()


def _metrics_authorized(authorization: str | None = Header(default=None)) -> None:
    # METRICS_TOKEN set -> require a bearer token.
    # unset + development/test -> open, so local Prometheus keeps working.
    # unset + production -> 404 unless METRICS_PUBLIC=true.
    expected = (settings.metrics_token or "").strip()
    if not expected:
        if settings.metrics_public or not settings.is_production:
            return
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    provided = ""
    if authorization and authorization.lower().startswith("bearer "):
        provided = authorization[7:].strip()
    if not hmac.compare_digest(provided, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "unauthorized", "message": "Metrics token required"},
            headers={"WWW-Authenticate": "Bearer"},
        )


@router.get("/metrics", include_in_schema=False, dependencies=[Depends(_metrics_authorized)])
def metrics() -> Response:
    return Response(content=generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)
