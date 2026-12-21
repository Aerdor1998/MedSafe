"""Limite de corpo, request id, IP do cliente e ajuste de colunas de auditoria."""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from backend.app.middleware.body_limit import BodySizeLimitMiddleware
from backend.app.middleware.request_id import RequestIdMiddleware
from backend.app.utils import audit_logger as audit_module
from backend.app.utils.client_ip import get_client_ip


@pytest.fixture
def client():
    app = FastAPI()
    app.add_middleware(
        BodySizeLimitMiddleware,
        max_body_bytes=1000,
        upload_max_bytes=5000,
        upload_path_prefixes=("/upload/",),
    )
    app.add_middleware(RequestIdMiddleware)

    @app.post("/echo")
    async def echo(request: Request):
        body = await request.body()
        return {"size": len(body), "request_id": request.state.request_id}

    @app.post("/upload/file")
    async def upload(request: Request):
        return {"size": len(await request.body())}

    @app.get("/audit-context")
    async def audit_context():
        return audit_module.audit_logger._get_request_info()

    return TestClient(app)


class TestBodySizeLimit:
    def test_body_within_limit_is_accepted(self, client):
        response = client.post("/echo", content=b"x" * 1000)

        assert response.status_code == 200
        assert response.json()["size"] == 1000

    def test_declared_oversized_body_is_rejected_before_reading(self, client):
        response = client.post("/echo", content=b"x" * 1001)

        assert response.status_code == 413
        assert "too large" in response.json()["detail"]

    def test_chunked_oversized_body_is_cut_off(self, client):
        """Sem Content-Length (streaming) o limite vale pelos bytes recebidos."""

        def chunks():
            for _ in range(30):
                yield b"x" * 100

        response = client.post("/echo", content=chunks())

        assert response.status_code == 413

    def test_upload_routes_use_the_upload_limit(self, client):
        accepted = client.post("/upload/file", content=b"x" * 5000)
        # limite de upload + folga de multipart (1 MiB)
        rejected = client.post("/upload/file", content=b"x" * (5000 + 1024 * 1024 + 1))

        assert accepted.status_code == 200
        assert rejected.status_code == 413


class TestRequestId:
    def test_safe_client_id_is_propagated(self, client):
        response = client.post(
            "/echo", content=b"", headers={"X-Request-ID": "abc-123"}
        )

        assert response.headers["X-Request-ID"] == "abc-123"
        assert response.json()["request_id"] == "abc-123"

    @pytest.mark.parametrize(
        "bad", ["a" * 37, "id with spaces", "x\tinjected", "<script>"]
    )
    def test_unsafe_client_id_is_replaced(self, client, bad):
        response = client.post("/echo", content=b"", headers={"X-Request-ID": bad})

        generated = response.headers["X-Request-ID"]
        assert generated != bad
        assert len(generated) == 36

    def test_audit_logger_sees_the_current_request(self, client):
        """Antes: audit_logs gravava ip/endpoint/método sempre NULL."""
        info = client.get("/audit-context", headers={"X-Request-ID": "req-1"}).json()

        assert info["endpoint"] == "/audit-context"
        assert info["http_method"] == "GET"
        assert info["request_id"] == "req-1"
        assert info["ip_address"] == "testclient" or info["ip_address"] == "unknown"

    def test_audit_context_is_cleared_after_the_request(self, client):
        client.get("/audit-context")

        assert audit_module.audit_logger._get_request_info()["endpoint"] is None


def _request(headers, host="10.0.0.9"):
    return SimpleNamespace(headers=headers, client=SimpleNamespace(host=host))


class TestClientIp:
    def test_proxy_headers_are_ignored_by_default(self, monkeypatch):
        monkeypatch.delenv("TRUST_PROXY_HEADERS", raising=False)
        request = _request(
            {"X-Forwarded-For": "1.2.3.4", "CF-Connecting-IP": "5.6.7.8"}
        )

        assert get_client_ip(request) == "10.0.0.9"

    def test_trusted_proxy_prefers_cf_connecting_ip(self, monkeypatch):
        monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")
        request = _request(
            {"X-Forwarded-For": "1.2.3.4, 9.9.9.9", "CF-Connecting-IP": "5.6.7.8"}
        )

        assert get_client_ip(request) == "5.6.7.8"

    def test_trusted_proxy_falls_back_to_first_forwarded_for(self, monkeypatch):
        monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")

        assert (
            get_client_ip(_request({"X-Forwarded-For": "1.2.3.4, 9.9.9.9"}))
            == "1.2.3.4"
        )

    def test_garbage_header_falls_back_to_socket_peer(self, monkeypatch):
        monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")

        assert get_client_ip(_request({"X-Forwarded-For": "not-an-ip"})) == "10.0.0.9"

    def test_missing_peer_is_unknown(self, monkeypatch):
        monkeypatch.delenv("TRUST_PROXY_HEADERS", raising=False)

        assert get_client_ip(SimpleNamespace(headers={}, client=None)) == "unknown"


class TestAuditColumnFit:
    def test_long_values_are_truncated_to_column_size(self):
        fitted = audit_module._fit_audit_columns(
            {
                "request_id": "r" * 128,
                "user_email": "e" * 400,
                "error_message": "m" * 900,
                "action": "a" * 80,
                "details": "d" * 100,
            }
        )

        assert len(fitted["request_id"]) == 36
        assert len(fitted["user_email"]) == 255
        assert len(fitted["error_message"]) == 500
        assert len(fitted["action"]) == 50
        assert fitted["details"] == "d" * 100

    def test_non_uuid_user_id_becomes_null_instead_of_breaking_the_insert(self):
        valid = "fd89fc75-9dab-4139-b56e-24283d533bba"

        assert (
            audit_module._fit_audit_columns({"user_id": "anonymous"})["user_id"] is None
        )
        assert audit_module._fit_audit_columns({"user_id": valid})["user_id"] == valid
