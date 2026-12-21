"""Regressões da auditoria de segurança (2026-12)."""

import base64
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image


def _pdf(width: int, height: int, pages: int = 1) -> bytes:
    """PDF mínimo com páginas vazias do tamanho dado (em pontos)."""
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [%s] /Count %d >>"
        % (" ".join(f"{3 + i} 0 R" for i in range(pages)), pages),
    ]
    objects += [
        f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width} {height}] >>"
    ] * pages
    out, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n{body}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref}\n%%EOF"
    ).encode()
    return out


class TestPdfRenderBounds:
    """Um PDF de ~300 bytes com MediaBox gigante consumia >2 GB de RAM."""

    @pytest.mark.parametrize("size", [(9000, 9000), (20000, 14000), (144000, 144000)])
    def test_huge_pages_are_downscaled(self, size):
        from backend.app.agents.vision import MAX_PDF_RENDER_SIDE_PX, VisionAgent

        images = VisionAgent()._pdf_to_images(_pdf(*size, pages=2))

        assert len(images) == 2
        for encoded in images:
            width, height = Image.open(io.BytesIO(base64.b64decode(encoded))).size
            assert max(width, height) <= MAX_PDF_RENDER_SIDE_PX + 1

    def test_normal_page_keeps_full_resolution(self):
        from backend.app.agents.vision import VisionAgent

        (encoded,) = VisionAgent()._pdf_to_images(_pdf(595, 842))

        assert Image.open(io.BytesIO(base64.b64decode(encoded))).size == (1190, 1684)


class TestVisionEndpoint:
    @pytest.fixture
    def client(self, monkeypatch):
        import backend.app.routers.vision as vision_module

        monkeypatch.setattr(
            vision_module.app_settings, "allow_anonymous_analysis", True
        )
        app = FastAPI()
        app.include_router(vision_module.router)
        return TestClient(app)

    @staticmethod
    def _png(width, height):
        buffer = io.BytesIO()
        Image.new("1", (width, height)).save(buffer, format="PNG")
        return buffer.getvalue()

    def test_oversized_image_dimensions_are_rejected(self, client):
        files = {"file": ("big.png", self._png(8000, 6000), "image/png")}

        response = client.post("/api/v2/vision/analyze", files=files)

        assert response.status_code == 413

    def test_backend_failure_is_a_502_without_internal_details(self, client):
        """Antes: HTTP 200 com str(e) (host interno / corpo da resposta do Ollama)."""
        files = {"file": ("ok.png", self._png(10, 10), "image/png")}

        with patch(
            "backend.app.agents.vision.VisionAgent._call_ollama_vision",
            new=AsyncMock(
                side_effect=RuntimeError("connect to http://ollama-internal:11434")
            ),
        ):
            response = client.post("/api/v2/vision/analyze", files=files)

        assert response.status_code == 502
        assert "ollama" not in response.text.lower()
        assert "11434" not in response.text


class TestMetricsLabels:
    def _client(self):
        from backend.app.middleware.prometheus import PrometheusMiddleware

        app = FastAPI()
        app.add_middleware(PrometheusMiddleware)

        @app.get("/status/{session_id}")
        async def status(session_id: str):
            return {"ok": True}

        return TestClient(app)

    def test_labels_use_route_template_and_never_raw_paths(self):
        """Path cru como rótulo = série nova por UUID e por URL inexistente."""
        from backend.app.middleware.prometheus import http_requests_total

        client = self._client()
        for suffix in ("aaa-111", "bbb-222", "ccc-333"):
            client.get(f"/status/{suffix}")
            client.get(f"/does-not-exist-{suffix}")

        endpoints = {
            sample.labels["endpoint"]
            for metric in http_requests_total.collect()
            for sample in metric.samples
        }

        assert "/status/{session_id}" in endpoints
        assert "unmatched" in endpoints
        assert not any("aaa-111" in e or "does-not-exist" in e for e in endpoints)


class TestRealAppRouting:
    """Contra o app real (ordem de rotas/mounts), não um FastAPI() de teste."""

    def test_metrics_route_is_not_shadowed_by_the_static_mount(self, app):
        paths = [getattr(route, "path", None) for route in app.routes]

        assert "/metrics" in paths
        # O mount de "/" (path "") casa com tudo: precisa vir DEPOIS de /metrics
        assert paths.index("/metrics") < paths.index("")

    def test_metrics_endpoint_answers(self, client):
        with patch("backend.app.middleware.prometheus.update_metrics"):
            response = client.get("/metrics")

        assert response.status_code == 200
        assert "http_requests_total" in response.text

    def test_cache_admin_endpoints_require_authentication(self, client):
        assert client.get("/api/v1/monitoring/cache/stats").status_code in (401, 403)
        assert client.post("/api/v1/monitoring/cache/clear").status_code in (401, 403)


class TestErrorTrackingScrubbing:
    def test_event_never_carries_body_cookies_or_credentials(self):
        from backend.app.utils.error_tracking import _scrub_event

        event = _scrub_event(
            {
                "request": {
                    "data": {"current_password": "Senha-Antiga-123"},
                    "cookies": {"session": "abc"},
                    "query_string": "token=abc",
                    "headers": {"Authorization": "Bearer abc", "Accept": "*/*"},
                },
                "message": "falha para joao@example.com",
                "exception": {"values": [{"value": "erro: joao@example.com"}]},
            },
            None,
        )

        assert "data" not in event["request"]
        assert "cookies" not in event["request"]
        assert "query_string" not in event["request"]
        assert event["request"]["headers"]["Authorization"] == "[REDACTED]"
        assert "joao@example.com" not in str(event)

    def test_init_disables_request_bodies(self):
        from backend.app.utils import error_tracking

        settings = SimpleNamespace(
            sentry_dsn="http://key@127.0.0.1:9/1",
            environment="development",
            app_version="2.0.0",
            sentry_traces_sample_rate=0.0,
        )
        with patch("sentry_sdk.init") as init:
            assert error_tracking.setup_error_tracking(settings) is True

        kwargs = init.call_args.kwargs
        assert kwargs["max_request_body_size"] == "never"
        assert kwargs["send_default_pii"] is False
        assert kwargs["before_send"] is error_tracking._scrub_event


def test_openfda_query_term_cannot_alter_the_query():
    from backend.app.services.openfda_service import _query_term

    assert '"' not in _query_term('aspirin" OR openfda.brand_name:"warfarin')
    assert ":" not in _query_term('aspirin" OR openfda.brand_name:"warfarin')
    assert _query_term("ácido acetilsalicílico") == "ácido acetilsalicílico"
    assert len(_query_term("x" * 500)) == 100
