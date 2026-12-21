"""Limite de tamanho do corpo da requisição (ASGI puro).

No caminho padrão de produção (Cloudflare Tunnel → API) não há nginx na frente,
então o ``client_max_body_size`` não se aplica. O FastAPI lê e faz o parse do
corpo inteiro ANTES do handler — onde ficam a autenticação e o rate limit —, de
modo que um POST anônimo de dezenas de MB custava memória/disco do container.

Este middleware recusa pelo ``Content-Length`` e, para corpos em streaming
(chunked), conta os bytes recebidos e interrompe ao passar do limite.
"""

from __future__ import annotations

import json
from typing import Iterable, Tuple

from starlette.types import ASGIApp, Message, Receive, Scope, Send

DEFAULT_MAX_BODY_BYTES = 1024 * 1024  # 1 MiB: folga ampla para payloads JSON
MULTIPART_OVERHEAD_BYTES = 1024 * 1024  # boundaries + campos de formulário


class _BodyTooLarge(Exception):
    """Corpo em streaming passou do limite."""


class BodySizeLimitMiddleware:
    """Responde 413 quando o corpo excede o limite da rota."""

    def __init__(
        self,
        app: ASGIApp,
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
        upload_max_bytes: int = 10 * 1024 * 1024,
        upload_path_prefixes: Iterable[str] = ("/api/v2/vision/",),
    ) -> None:
        self.app = app
        self.max_body_bytes = max_body_bytes
        self.upload_max_bytes = upload_max_bytes + MULTIPART_OVERHEAD_BYTES
        self.upload_path_prefixes: Tuple[str, ...] = tuple(upload_path_prefixes)

    def _limit_for(self, path: str) -> int:
        if path.startswith(self.upload_path_prefixes):
            return self.upload_max_bytes
        return self.max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        limit = self._limit_for(scope.get("path", ""))

        declared = None
        for name, value in scope.get("headers") or []:
            if name == b"content-length":
                try:
                    declared = int(value)
                except ValueError:
                    declared = None
                break
        if declared is not None and declared > limit:
            await self._reject(send, limit)
            return

        received = 0
        response_started = False

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body") or b"")
                if received > limit:
                    raise _BodyTooLarge()
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except _BodyTooLarge:
            if not response_started:
                await self._reject(send, limit)

    @staticmethod
    async def _reject(send: Send, limit: int) -> None:
        body = json.dumps(
            {"detail": f"Request body too large (limit: {limit} bytes)"}
        ).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    (b"connection", b"close"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
