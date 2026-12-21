"""
Request ID / Correlation ID middleware.

Goals:
- Ensure every request has a stable request_id for logging and debugging
- Propagate request_id via response header (X-Request-ID)

Behavior:
- If client provides X-Request-ID, reuse it (trimmed, length-limited)
- Otherwise generate a UUID4
"""

from __future__ import annotations

import re
import uuid

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from ..utils.audit_logger import bind_audit_request, reset_audit_request

# Cabe na coluna audit_logs.request_id (VARCHAR 36): UUID ou token curto.
_SAFE_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{1,36}")


class RequestIdMiddleware(BaseHTTPMiddleware):
    header_name: str = "X-Request-ID"

    async def dispatch(self, request: Request, call_next) -> Response:
        # Só reaproveita IDs com formato seguro: o valor vai para logs e para
        # a trilha de auditoria (evita injeção de conteúdo arbitrário).
        incoming = (request.headers.get(self.header_name) or "").strip()
        if incoming and _SAFE_REQUEST_ID.fullmatch(incoming):
            request_id = incoming
        else:
            request_id = str(uuid.uuid4())

        # Store on request state for other middlewares/handlers
        request.state.request_id = request_id

        # Disponibiliza a requisição para a trilha de auditoria (IP, endpoint,
        # request_id) em qualquer ponto do handler, por contexto assíncrono.
        token = bind_audit_request(request)
        try:
            response = await call_next(request)
        finally:
            reset_audit_request(token)
        response.headers[self.header_name] = request_id
        return response
