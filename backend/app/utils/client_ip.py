"""Resolução única do IP do cliente atrás de proxies.

Rate limiting, auditoria e sessões precisam concordar sobre "quem é o cliente".
Antes cada módulo decidia sozinho: o rate limiter só confiava em cabeçalhos com
``TRUST_PROXY_HEADERS=true``, enquanto a auditoria aceitava qualquer
``X-Forwarded-For`` enviado pelo cliente (IP forjável na trilha de auditoria).
"""

from __future__ import annotations

import os
from ipaddress import ip_address
from typing import Optional

from starlette.requests import HTTPConnection

_TRUE_VALUES = {"1", "true", "yes"}


def trust_proxy_headers() -> bool:
    """True quando o deploy declara que há um proxy confiável na frente."""
    return os.getenv("TRUST_PROXY_HEADERS", "false").lower() in _TRUE_VALUES


def _valid_ip(candidate: Optional[str]) -> Optional[str]:
    if not candidate:
        return None
    try:
        return str(ip_address(candidate.strip()))
    except ValueError:
        return None


def get_client_ip(request: HTTPConnection) -> str:
    """IP do cliente; cabeçalhos de proxy só valem com TRUST_PROXY_HEADERS=true.

    Ordem com proxy confiável: ``CF-Connecting-IP`` (Cloudflare Tunnel), depois
    o primeiro ``X-Forwarded-For``. O nginx do profile ``tls`` sobrescreve os
    dois, então um valor enviado pelo cliente não chega aqui.
    """
    candidates = []
    if trust_proxy_headers():
        candidates.append(request.headers.get("CF-Connecting-IP"))
        candidates.append((request.headers.get("X-Forwarded-For") or "").split(",")[0])
    candidates.append(request.client.host if request.client else None)

    for candidate in candidates:
        ip = _valid_ip(candidate)
        if ip:
            return ip
    return "unknown"
