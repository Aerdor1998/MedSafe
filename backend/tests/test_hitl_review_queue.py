"""Fila de revisão humana: GET /api/v2/hitl/queue.

Única rota em que um usuário lê a análise de outro — só para quem pode aprovar,
só para casos pendentes, sempre com registro de auditoria.
"""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.app.routers import langgraph as langgraph_module


def _job(session_id, user_id, risk="critical", **state_extra):
    return SimpleNamespace(
        id=f"job-{session_id}",
        session_id=session_id,
        triage_id=None,
        user_id=user_id,
        status="awaiting_review",
        created_at=datetime.now(timezone.utc) - timedelta(minutes=30),
        payload={
            "medication": "AAS 100mg",
            "notes": "dor torácica",
            "patient_data": {
                "age": 70,
                "sex": "M",
                "current_medications": ["varfarina"],
                "allergies": ["penicilina"],
            },
        },
        state={
            "risk_level": risk,
            "risk_score": 90,
            "confidence_score": 0.44,
            "escalation_reasons": ["Interacao CRITICA identificada"],
            "interactions": [
                {
                    "drug1": "Warfarin",
                    "drug2": "Acetylsalicylic acid",
                    "severity": "critical",
                }
            ],
            "contraindications": [],
            "structured_recommendations": {"header": "ALERTA CRITICO"},
            **state_extra,
        },
    )


@pytest.fixture
def setup():
    """App com o router, sessão de banco falsa e audit logger espionado."""
    app = FastAPI()
    app.include_router(langgraph_module.router)
    db = MagicMock()
    query = db.query.return_value
    query.filter.return_value = query
    query.order_by.return_value = query
    query.offset.return_value = query
    query.limit.return_value = query

    @contextmanager
    def db_context():
        yield db

    audit = AsyncMock()
    patches = [
        patch.object(langgraph_module, "get_db_context", side_effect=db_context),
        patch.object(
            langgraph_module,
            "get_settings",
            return_value=SimpleNamespace(enable_hitl=True),
        ),
        patch.object(langgraph_module.audit_logger, "log", new=audit),
    ]
    for item in patches:
        item.start()
    try:
        yield SimpleNamespace(app=app, client=TestClient(app), query=query, audit=audit)
    finally:
        for item in patches:
            item.stop()


def _as_reviewer(app, reviewer_id="pharmacist-1"):
    from backend.app.auth.rbac import can_approve_analysis

    app.dependency_overrides[can_approve_analysis] = lambda: reviewer_id


def test_reviewer_sees_pending_cases_from_other_users(setup):
    """Antes: a fila só listava os casos do próprio usuário."""
    _as_reviewer(setup.app)
    setup.query.count.return_value = 2
    setup.query.all.return_value = [
        _job("s-other", "physician-9"),
        _job("s-mine", "pharmacist-1", risk="high"),
    ]

    response = setup.client.get("/api/v2/hitl/queue")

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 2
    other, mine = body["items"]
    assert other["session_id"] == "s-other"
    assert other["requested_by"] == "physician-9"
    assert other["submitted_by_me"] is False
    assert mine["submitted_by_me"] is True


def test_review_package_carries_the_clinical_content_needed_to_decide(setup):
    """Antes: o cartão mostrava só medicamentos, idade e peso (revisão às cegas)."""
    _as_reviewer(setup.app)
    setup.query.count.return_value = 1
    setup.query.all.return_value = [
        _job("s-1", "physician-9", analysis_metadata={"partial_analysis": True})
    ]

    item = setup.client.get("/api/v2/hitl/queue").json()["items"][0]

    assert item["medication"] == "AAS 100mg"
    assert item["risk_level"] == "critical"
    assert item["partial_analysis"] is True
    assert item["escalation_reasons"] == ["Interacao CRITICA identificada"]
    assert item["interactions"][0]["drug1"] == "Warfarin"
    assert item["patient"]["current_medications"] == ["varfarina"]
    assert item["patient"]["allergies"] == ["penicilina"]
    assert item["structured_recommendations"] == {"header": "ALERTA CRITICO"}
    assert 1700 <= item["waiting_seconds"] <= 1900


def test_only_awaiting_review_jobs_are_queried(setup):
    """Casos concluídos/rejeitados de terceiros continuam inacessíveis."""
    _as_reviewer(setup.app)
    setup.query.count.return_value = 0
    setup.query.all.return_value = []

    setup.client.get("/api/v2/hitl/queue")

    conditions = " ".join(str(arg) for arg in setup.query.filter.call_args.args)
    assert "analysis_jobs.status" in conditions
    literal = setup.query.filter.call_args.args[0].right.value
    assert literal == "awaiting_review"


def test_every_read_is_audited_with_the_sessions_shown(setup):
    _as_reviewer(setup.app)
    setup.query.count.return_value = 2
    setup.query.all.return_value = [
        _job("s-other", "physician-9"),
        _job("s-mine", "pharmacist-1"),
    ]

    setup.client.get("/api/v2/hitl/queue")

    setup.audit.assert_awaited_once()
    call = setup.audit.await_args
    assert call.args[1] == "hitl_queue_viewed"
    assert call.kwargs["user_id"] == "pharmacist-1"
    assert call.kwargs["details"]["sessions"] == ["s-other", "s-mine"]
    assert call.kwargs["details"]["others"] == 1


def test_anonymous_caller_is_refused(setup):
    response = setup.client.get("/api/v2/hitl/queue")

    assert response.status_code in (401, 403)
    setup.audit.assert_not_awaited()


def test_role_without_approve_permission_is_refused(setup):
    """READONLY/auditor não lê casos de terceiros."""
    import backend.app.auth.rbac as rbac
    from backend.app.auth.jwt import get_current_user
    from backend.app.auth.rbac import UserRole
    from backend.app.db.database import get_db

    user = MagicMock(role=UserRole.READONLY, is_active=True)
    user.is_locked.return_value = False
    setup.app.dependency_overrides[get_current_user] = lambda: "auditor-1"
    setup.app.dependency_overrides[get_db] = lambda: MagicMock()
    with patch.object(rbac, "get_user_from_db", return_value=user):
        response = setup.client.get("/api/v2/hitl/queue")

    assert response.status_code == 403
    setup.query.all.assert_not_called()
    setup.audit.assert_not_awaited()


@pytest.mark.parametrize("query", ["page=0", "per_page=0", "per_page=26", "page=x"])
def test_pagination_is_validated(setup, query):
    _as_reviewer(setup.app)

    assert setup.client.get(f"/api/v2/hitl/queue?{query}").status_code == 422


def test_queue_is_unavailable_when_hitl_is_disabled(setup):
    _as_reviewer(setup.app)
    with patch.object(
        langgraph_module,
        "get_settings",
        return_value=SimpleNamespace(enable_hitl=False),
    ):
        response = setup.client.get("/api/v2/hitl/queue")

    assert response.status_code == 410
