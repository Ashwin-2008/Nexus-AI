import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1.metrics import router as metrics_router
from app.api.v1.router import api_router
from app.core.config import settings
from app.core.errors import register_exception_handlers
from app.core.http import SecurityHeadersMiddleware
from app.core.ratelimit import limiter

logger = logging.getLogger(__name__)

# Explicit instead of "*": the API only needs these verbs and headers.
_ALLOWED_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
_ALLOWED_HEADERS = [
    "Authorization",
    "Content-Type",
    "Accept",
    "Origin",
    "X-Requested-With",
    "X-Request-ID",
    "Cache-Control",
    "Last-Event-ID",
]


def create_app() -> FastAPI:
    app = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        docs_url="/docs" if settings.docs_active else None,
        redoc_url="/redoc" if settings.docs_active else None,
        openapi_url="/openapi.json" if settings.docs_active else None,
    )

    # Application-level rate limiting. Routes opt in via app.core.ratelimit;
    # nginx limits stay the first line of defence for the self-hosted stack.
    if limiter is not None:
        from slowapi import _rate_limit_exceeded_handler
        from slowapi.errors import RateLimitExceeded
        from slowapi.middleware import SlowAPIMiddleware

        app.state.limiter = limiter
        app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
        app.add_middleware(SlowAPIMiddleware)

    app.add_middleware(SecurityHeadersMiddleware)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins_list,
        allow_credentials=True,
        allow_methods=_ALLOWED_METHODS,
        allow_headers=_ALLOWED_HEADERS,
    )

    register_exception_handlers(app)
    app.include_router(api_router, prefix=settings.api_v1_prefix)
    app.include_router(metrics_router, tags=["monitoring"])

    @app.get("/")
    async def root() -> dict:
        return {"service": "nexus-ai-backend", "status": "running"}

    return app


app = create_app()
