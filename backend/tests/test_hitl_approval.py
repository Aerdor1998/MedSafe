"""Public API coverage for the human review continuation flow."""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch


def test_pharmacist_can_reject_hitl_analysis_and_read_terminal_status(app, client):
    """A pharmacist reviewer can reject a saved analysis without rerunning it."""
    from backend.app.auth.jwt import get_optional_current_user
    from backend.app.auth.rbac import can_approve_analysis
    from backend.app.routers import langgraph as langgraph_module

    job = SimpleNamespace(
        id="job-1",
        session_id="review-session",
        user_id="pharmacist-1",
        triage_id=None,
        status="awaiting_review",
        payload={"patient_data": {}},
        created_at=None,
        finished_at=None,
        state={
            "session_id": "review-session",
            "triage_id": "triage-1",
            "report_id": "report-1",
            "status": "awaiting_human_review",
            "risk_level": "high",
            "confidence_score": 0.91,
            "interactions": [],
            "contraindications": [],
            "dosage_adjustments": [],
            "adverse_reactions": [],
            "evidence_links": [],
            "timestamps": {},
        },
    )

    class FakeOrchestrator:
        async def get_job_by_session(self, session_id):
            return job if session_id == job.session_id else None

    triage = SimpleNamespace(status="awaiting_review")
    report = SimpleNamespace(
        id="report-1",
        is_final=False,
        confidence_score=0.0,
        status="draft",
        risk_level="high",
    )

    def _query(result):
        q = MagicMock()
        q.filter.return_value = q
        q.order_by.return_value = q
        q.with_for_update.return_value = q
        q.first.return_value = result
        return q

    job_query = _query(job)
    db = MagicMock()
    # Ordem da transação única: job (com lock) -> triagem -> laudo
    db.query.side_effect = [job_query, _query(triage), _query(report)]

    @contextmanager
    def db_context():
        yield db

    orchestrator = FakeOrchestrator()
    app.dependency_overrides[can_approve_analysis] = lambda: "pharmacist-1"
    app.dependency_overrides[get_optional_current_user] = lambda: "pharmacist-1"
    try:
        with patch.object(
            langgraph_module, "get_orchestrator", return_value=orchestrator
        ), patch.object(
            langgraph_module, "get_db_context", side_effect=db_context
        ), patch.object(
            langgraph_module,
            "get_settings",
            return_value=SimpleNamespace(enable_hitl=True),
        ):
            decision = client.post(
                "/api/v2/hitl/approve",
                json={
                    "session_id": "review-session",
                    "approved": False,
                    "physician_notes": "Interaction remains unsafe",
                },
            )
            status = client.get("/api/v2/status/review-session")
    finally:
        app.dependency_overrides.pop(can_approve_analysis, None)
        app.dependency_overrides.pop(get_optional_current_user, None)

    assert decision.status_code == 200
    assert decision.json()["status"] == "rejected"
    assert decision.json()["message"] == "Analysis rejected by reviewer pharmacist-1."
    assert status.status_code == 200
    assert status.json()["status"] == "rejected"
    assert status.json()["report_id"] == "report-1"
    assert "hitl_completed" in status.json()["final_report"]["timestamps"]
    assert triage.status == "rejected"
    assert report.status == "rejected"
    # Decisão atômica: job lido com lock de linha e gravado na mesma transação
    job_query.with_for_update.assert_called_once()
    db.commit.assert_called_once()
    review = db.add.call_args.args[0]
    assert review.reviewer_id == "pharmacist-1"
    assert review.approved is False
    assert review.session_id == "review-session"


def _hitl_client(app, client, job, db):
    """Monta os patches comuns e devolve um callable que faz o POST."""
    from backend.app.auth.rbac import can_approve_analysis
    from backend.app.routers import langgraph as langgraph_module

    @contextmanager
    def db_context():
        yield db

    def post(payload):
        app.dependency_overrides[can_approve_analysis] = lambda: "reviewer-1"
        try:
            with patch.object(
                langgraph_module, "get_db_context", side_effect=db_context
            ), patch.object(
                langgraph_module,
                "get_settings",
                return_value=SimpleNamespace(enable_hitl=True),
            ):
                return client.post("/api/v2/hitl/approve", json=payload)
        finally:
            app.dependency_overrides.pop(can_approve_analysis, None)

    return post


def _job(status="awaiting_review", triage_id=None):
    return SimpleNamespace(
        id="job-1",
        session_id="s-1",
        user_id="requester-1",
        triage_id=triage_id,
        status=status,
        payload={"patient_data": {}},
        finished_at=None,
        state={
            "session_id": "s-1",
            "risk_level": "critical",
            "confidence_score": 0.8,
            "interactions": [],
            "contraindications": [],
            "timestamps": {},
        },
    )


def _db_returning(*results):
    db = MagicMock()
    queries = []
    for result in results:
        q = MagicMock()
        q.filter.return_value = q
        q.order_by.return_value = q
        q.with_for_update.return_value = q
        q.first.return_value = result
        queries.append(q)
    db.query.side_effect = queries
    return db


def test_review_row_is_written_even_without_persisted_triage(app, client):
    """save_to_db=false não pode apagar o rastro da decisão clínica."""
    job = _job(triage_id=None)
    db = _db_returning(job)

    response = _hitl_client(app, client, job, db)(
        {"session_id": "s-1", "approved": True}
    )

    assert response.status_code == 200
    assert response.json()["status"] == "completed"
    review = db.add.call_args.args[0]
    assert review.triage_id is None
    assert review.reviewer_id == "reviewer-1"
    assert review.approved is True
    assert job.status == "completed"
    assert job.state["human_approved"] is True
    db.commit.assert_called_once()


def test_already_decided_session_is_refused_without_writing(app, client):
    """Segunda decisão (ex.: corrida aprovar x rejeitar) não grava nada."""
    job = _job(status="completed")
    db = _db_returning(job)

    response = _hitl_client(app, client, job, db)(
        {"session_id": "s-1", "approved": False}
    )

    assert response.status_code == 400
    db.add.assert_not_called()
    db.commit.assert_not_called()
    assert job.status == "completed"


def test_unknown_session_returns_404(app, client):
    db = _db_returning(None)

    response = _hitl_client(app, client, None, db)(
        {"session_id": "nope", "approved": True}
    )

    assert response.status_code == 404


def test_invalid_modifications_are_rejected_before_touching_the_job(app, client):
    """Antes: dosage_adjustments='x' era persistido e /status passava a dar 500."""
    db = _db_returning(_job())
    post = _hitl_client(app, client, None, db)

    bad_type = post(
        {
            "session_id": "s-1",
            "approved": True,
            "modifications": {"dosage_adjustments": "x"},
        }
    )
    bad_risk = post(
        {
            "session_id": "s-1",
            "approved": True,
            "modifications": {"risk_level": "nenhum"},
        }
    )
    unknown = post(
        {
            "session_id": "s-1",
            "approved": True,
            "modifications": {"status": "completed"},
        }
    )

    assert (bad_type.status_code, bad_risk.status_code, unknown.status_code) == (
        422,
        422,
        422,
    )
    db.query.assert_not_called()


def test_reviewer_risk_override_is_applied_to_state_and_report(app, client):
    job = _job(triage_id="triage-1")
    job.state["triage_id"] = "triage-1"
    triage = SimpleNamespace(status="awaiting_review")
    report = SimpleNamespace(
        id="report-1",
        is_final=False,
        confidence_score=0.0,
        status="draft",
        risk_level="critical",
    )
    db = _db_returning(job, triage, report)

    response = _hitl_client(app, client, job, db)(
        {
            "session_id": "s-1",
            "approved": True,
            "physician_notes": "Dose ajustada, INR semanal",
            "modifications": {"risk_level": "high"},
        }
    )

    assert response.status_code == 200
    assert response.json()["risk_level"] == "high"
    assert report.risk_level == "high"
    assert report.is_final is True
    assert job.state["risk_level"] == "high"
    assert db.add.call_args.args[0].modifications == {"risk_level": "high"}
