"""
Middlewares personalizados do MedSafe
"""

# IMPORTANTE: Import logging ANTES dos imports locais para evitar shadowing
import logging as stdlib_logging
import os

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from slowapi.errors import RateLimitExceeded

from .body_limit import DEFAULT_MAX_BODY_BYTES, BodySizeLimitMiddleware
from .db_query_count import DBQueryCountMiddleware
from .deprecation import DeprecationMiddleware
from .logging import LoggingMiddleware  # Nosso middleware de logging
from .metrics import MetricsMiddleware
from .prometheus import PrometheusMiddleware, setup_prometheus
from .rate_limit import limiter, rate_limit_exceeded_handler
from .request_id import RequestIdMiddleware
from .security import SecurityHeadersMiddleware, add_security_headers

logger = stdlib_logging.getLogger(__name__)

__all__ = [
    "add_security_headers",
    "SecurityHeadersMiddleware",
    "LoggingMiddleware",
    "MetricsMiddleware",
    "DeprecationMiddleware",
    "register_middlewares",
]


def register_middlewares(app: FastAPI, settings) -> None:
    """
    Register all middlewares on the FastAPI application.

    This centralizes middleware registration for cleaner main.py
    and better testability.

    Args:
        app: FastAPI application instance
        settings: Application settings instance
    """
    # ORDEM: add_middleware empilha — o ÚLTIMO adicionado é o mais externo.
    # Externo → interno: RequestId, BodySizeLimit, Deprecation, Prometheus,
    # CORS, TrustedHost, SecurityHeaders, (DBQueryCount), Logging.
    # RequestId precisa ser o mais externo: antes era o mais interno e o
    # LoggingMiddleware sempre registrava request_id=None.
    app.add_middleware(LoggingMiddleware)

    if getattr(settings, "debug", False) or getattr(settings, "testing", False):
        app.add_middleware(DBQueryCountMiddleware)

    app.add_middleware(SecurityHeadersMiddleware)

    is_testing = bool(getattr(settings, "testing", False)) or os.getenv(
        "TESTING", ""
    ).lower() in {"1", "true", "yes"}
    if (not settings.debug) and (not is_testing):
        allowed_hosts = (
            settings.allowed_hosts
            if hasattr(settings, "allowed_hosts")
            else ["localhost"]
        )
        if "*" not in allowed_hosts:
            app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.allowed_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, rate_limit_exceeded_handler)

    app.add_middleware(PrometheusMiddleware)
    setup_prometheus()

    app.add_middleware(DeprecationMiddleware)

    # Recusa corpos grandes antes de qualquer parse/autenticação.
    app.add_middleware(
        BodySizeLimitMiddleware,
        max_body_bytes=int(
            getattr(settings, "max_request_body_size", DEFAULT_MAX_BODY_BYTES)
        ),
        upload_max_bytes=int(getattr(settings, "max_upload_size", 10 * 1024 * 1024)),
    )

    app.add_middleware(RequestIdMiddleware)
    logger.info("Middleware stack initialized")
