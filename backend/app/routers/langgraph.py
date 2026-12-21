"""
FastAPI Router for MedSafe LangGraph Multi-Agent System v2 - Enhanced

CONSOLIDATED API v2 with:
- Database persistence (Triage, Report models)
- Rate limiting
- JWT authentication
- Complete CRUD operations
- HITL workflows
- Idempotency support

PATTERN: RESTful API for agent orchestration + persistence
SKILLS: @fastapi-templates, @api-design-principles, @ultrathink
"""

import logging
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, List, Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import case

from ..auth.rbac import (
    analysis_creator,
    analysis_reader,
    analysis_reader_required,
    can_approve_analysis,
)
from ..config import settings as app_settings
from ..db.database import get_db_context
from ..db.models import AnalysisJob, HITLReview, Report, Triage
from ..langgraph_agents import get_settings
from ..langgraph_agents.graph import finalize_report
from ..langgraph_agents.hitl_agent import create_hitl_agent
from ..middleware.rate_limit import limiter
from ..services.analysis_orchestrator import _json_serialize_state, get_orchestrator
from ..services.response_formatter import compute_accuracy
from ..utils.audit_logger import AuditEventType, AuditSeverity, audit_logger

logger = logging.getLogger(__name__)

# Create router
router = APIRouter(prefix="/api/v2", tags=["LangGraph Multi-Agent v2"])


def serialize_risk_level(value: Any) -> str:
    """Serializa risk_level para o contrato da API.

    Sempre retorna um membro do enum RiskLevel em minúsculo
    ('critical'|'high'|'medium'|'low') ou 'unknown' — nunca
    representações cruas como 'RiskLevel.LOW'.
    """
    from ..langgraph_agents.state import normalize_risk_level

    return normalize_risk_level(value)


def _calibrated_accuracy(result: Dict[str, Any], job: Any) -> tuple:
    """Calcula (raw_confidence, accuracy_score) calibrado para respostas da API.

    Mesma métrica em todos os caminhos que montam AnalyzeResponse
    (/status e /hitl/approve): usa confidence_score + completude da
    anamnese + nível de crítica via compute_accuracy.
    """
    patient_info = (
        result.get("patient_data") or job.payload.get("patient_data", {})
        if job.payload
        else {}
    )
    raw_confidence = result.get("confidence_score", 0.0) or 0.0

    # Only compute accuracy if we have confidence data
    if (
        raw_confidence > 0
        or result.get("interactions")
        or result.get("contraindications")
    ):
        accuracy_score, _ = compute_accuracy(result, patient_info)
    else:
        accuracy_score = raw_confidence
    return round(raw_confidence, 4), round(accuracy_score, 4)


# ============================================================================
# STANDARDIZED ERROR RESPONSES (RFC 7807 Problem Details)
# ============================================================================


class ProblemDetail(BaseModel):
    """RFC 7807 Problem Details for HTTP APIs"""

    type: str = Field(
        default="about:blank", description="URI identifying the problem type"
    )
    title: str = Field(..., description="Short, human-readable summary")
    status: int = Field(..., description="HTTP status code")
    detail: Optional[str] = Field(None, description="Human-readable explanation")
    instance: Optional[str] = Field(
        None, description="URI identifying the specific occurrence"
    )

    # Extended fields for MedSafe
    code: Optional[str] = Field(None, description="Machine-readable error code")
    request_id: Optional[str] = Field(None, description="Request ID for tracing")


def create_problem_response(
    status: int,
    title: str,
    detail: Optional[str] = None,
    code: Optional[str] = None,
    request_id: Optional[str] = None,
) -> JSONResponse:
    """Create a standardized RFC 7807 problem response."""
    problem = ProblemDetail(
        type=f"https://medsafe.local/problems/{code}" if code else "about:blank",
        title=title,
        status=status,
        detail=detail,
        code=code,
        request_id=request_id,
    )
    return JSONResponse(
        status_code=status, content=problem.model_dump(exclude_none=True)
    )


# ============================================================================
# IDEMPOTENCY SUPPORT
# ============================================================================


async def _find_existing_job_by_idempotency_key(
    idempotency_key: str,
    user_id: str,
) -> Optional[AnalysisJob]:
    """Find an existing job by idempotency key within a time window.

    NOTE: Only returns jobs that are NOT failed - failed jobs should be retried.
    """
    from datetime import timedelta

    with get_db_context() as db:
        # Look for jobs created in the last hour with the same idempotency key
        # Exclude failed jobs so they can be retried
        cutoff = datetime.utcnow() - timedelta(hours=1)

        jobs = (
            db.query(AnalysisJob)
            .filter(
                AnalysisJob.user_id == user_id,
                AnalysisJob.created_at >= cutoff,
                AnalysisJob.status != "failed",  # Don't return failed jobs for retry
            )
            .all()
        )

        # Filter in Python for JSON field match
        for job in jobs:
            if job.payload and job.payload.get("idempotency_key") == idempotency_key:
                return job

        return None


MAX_ACTIVE_JOBS_PER_USER = 5


async def _count_active_jobs(user_id: str) -> int:
    """Jobs do usuário ainda na fila ou em execução."""
    with get_db_context() as db:
        return (
            db.query(AnalysisJob)
            .filter(
                AnalysisJob.user_id == user_id,
                AnalysisJob.status.in_(("pending", "running")),
            )
            .count()
        )


# ============================================================================
# REQUEST/RESPONSE MODELS
# ============================================================================


# Limites de entrada: o payload vai inteiro para o prompt do LLM e para colunas
# JSON; sem teto, um único request pode estourar contexto, memória e latência.
MAX_NAME_LENGTH = 200
MAX_LIST_ITEMS = 50
MAX_NOTES_LENGTH = 2000
MAX_SESSION_ID_LENGTH = 64


def _clean_string_list(values: Any) -> Any:
    """Remove espaços/itens vazios e valida tamanho de listas clínicas."""
    if values is None:
        return []
    if not isinstance(values, list):
        return values  # deixa o Pydantic reportar o tipo errado
    cleaned = []
    for item in values:
        if not isinstance(item, str):
            raise ValueError("list items must be strings")
        item = item.strip()
        if not item:
            continue
        if len(item) > MAX_NAME_LENGTH:
            raise ValueError(f"list items must have at most {MAX_NAME_LENGTH} chars")
        cleaned.append(item)
    if len(cleaned) > MAX_LIST_ITEMS:
        raise ValueError(f"list must have at most {MAX_LIST_ITEMS} items")
    return cleaned


class PatientData(BaseModel):
    """
    Patient information for analysis

    EXPANDED SCHEMA (2025-12-03):
    - Added detailed renal/hepatic function parameters
    - Added demographic fields for dose calculation
    - Added lactation status

    SAFETY: campos desconhecidos são rejeitados (422). Um nome de campo errado
    (ex.: ``medications_in_use`` em vez de ``current_medications``) era
    descartado em silêncio e a análise rodava sem os medicamentos em uso,
    devolvendo "baixo risco" para uma prescrição com interação crítica.
    """

    model_config = ConfigDict(extra="forbid")

    # Demographics
    age: Optional[int] = Field(None, ge=0, le=150, description="Patient age in years")
    weight: Optional[float] = Field(
        None, ge=0, le=500, description="Patient weight in kg"
    )
    height: Optional[float] = Field(
        None, ge=0, le=3.0, description="Patient height in meters"
    )
    sex: Optional[str] = Field(None, pattern="^[MF]$", description="Patient sex (M/F)")

    # Pregnancy and lactation
    pregnant: Optional[bool] = Field(False, description="Is patient pregnant")
    lactating: Optional[bool] = Field(False, description="Is patient breastfeeding")

    # Medical history
    conditions: List[str] = Field(
        default_factory=list, description="Medical conditions (CID codes)"
    )
    current_medications: List[str] = Field(
        default_factory=list, description="Current medications"
    )
    allergies: List[str] = Field(default_factory=list, description="Known allergies")

    # Renal function (detailed)
    renal_function: Optional[str] = Field(
        None, max_length=MAX_NAME_LENGTH, description="Renal function status (legacy)"
    )
    creatinine: Optional[float] = Field(
        None, ge=0, le=30, description="Serum creatinine (mg/dL)"
    )
    gfr: Optional[float] = Field(
        None, ge=0, le=200, description="GFR (mL/min/1.73m2) - calculated or measured"
    )
    renal_stage: Optional[str] = Field(
        None,
        pattern="^G[1-5][ab]?$",
        description="CKD stage (G1, G2, G3a, G3b, G4, G5)",
    )

    # Hepatic function (detailed)
    hepatic_function: Optional[str] = Field(
        None,
        max_length=MAX_NAME_LENGTH,
        description="Hepatic function status (legacy)",
    )
    alt: Optional[float] = Field(None, ge=0, le=10000, description="ALT/TGP (U/L)")
    ast: Optional[float] = Field(None, ge=0, le=10000, description="AST/TGO (U/L)")
    bilirubin: Optional[float] = Field(
        None, ge=0, le=50, description="Total bilirubin (mg/dL)"
    )
    child_pugh: Optional[str] = Field(
        None, pattern="^[ABC]$", description="Child-Pugh classification (A, B, C)"
    )

    # Additional clinical context
    previous_adverse_reactions: List[str] = Field(
        default_factory=list, description="Previous adverse drug reactions"
    )

    @field_validator(
        "conditions",
        "current_medications",
        "allergies",
        "previous_adverse_reactions",
        mode="before",
    )
    @classmethod
    def _validate_lists(cls, value: Any) -> Any:
        return _clean_string_list(value)


class AnalyzeRequest(BaseModel):
    """Request model for drug analysis"""

    # Extras no nível raiz continuam ignorados (contrato existente, ex.:
    # ``model_override``); os campos clínicos obrigatórios já falham com 422.
    model_config = ConfigDict(str_strip_whitespace=True)

    medication: str = Field(
        ...,
        min_length=1,
        max_length=MAX_NAME_LENGTH,
        description="Medication name to analyze",
    )
    patient_data: PatientData = Field(..., description="Patient information")
    # Legado: aceito por compatibilidade e IGNORADO — a identidade vem do JWT.
    user_id: Optional[str] = Field(
        None, max_length=MAX_NAME_LENGTH, description="Ignored (identity from JWT)"
    )
    notes: Optional[str] = Field(
        None, max_length=MAX_NOTES_LENGTH, description="Additional notes"
    )
    save_to_db: bool = Field(True, description="Save triage and report to database")


class StructuredRecommendations(BaseModel):
    """Structured clinical recommendations by category"""

    header: str = ""
    immediate_actions: List[str] = []
    monitoring_required: List[str] = []
    laboratory_tests: List[str] = []
    patient_alerts: List[str] = []
    alternatives: List[str] = []
    follow_up: List[str] = []
    patient_counseling: List[str] = []


class AnalyzeResponse(BaseModel):
    """
    Response model for analysis results

    ENHANCED (2025-12-03):
    - Added structured_recommendations for actionable clinical guidance
    - Added patient_risk_factors for context-aware analysis
    - Added severity_modified flag to track adjustments

    ENHANCED (2026-01-14):
    - Added accuracy_score (calibrated metric based on confidence + anamnesis + critique)
    """

    session_id: str
    job_id: Optional[str] = None
    triage_id: Optional[str] = None
    report_id: Optional[str] = None
    status: str
    risk_level: Optional[str] = None
    confidence_score: Optional[float] = None
    accuracy_score: Optional[float] = None  # Calibrated accuracy metric for UI
    risk_score: Optional[int] = None  # Nota numérica 0-100 da deliberação clínica

    # Findings
    interactions: List[Dict[str, Any]] = []
    contraindications: List[Dict[str, Any]] = []

    # Recommendations (legacy)
    dosage_adjustments: List[Dict[str, Any]] = []
    adverse_reactions: List[Dict[str, Any]] = []
    evidence_links: List[str] = []

    # NEW: Structured recommendations
    structured_recommendations: Optional[StructuredRecommendations] = None

    # NEW: Patient context impact
    patient_risk_factors: List[str] = []
    severity_modified: bool = False
    original_risk_level: Optional[str] = None

    # HITL escalation
    requires_human_review: bool = False
    escalation_reasons: List[str] = []

    # Full report
    final_report: Optional[Dict[str, Any]] = None
    message: Optional[str] = None
    created_at: Optional[datetime] = None


class HITLModifications(BaseModel):
    """Ajustes que o revisor pode aplicar ao laudo.

    Tipado e fechado: antes era ``Dict[str, Any]`` — um ``dosage_adjustments``
    com tipo errado era persistido e deixava ``/status`` daquela sessão
    respondendo 500 para sempre.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    risk_level: Optional[Literal["critical", "high", "medium", "low"]] = None
    dosage_adjustments: Optional[List[Dict[str, Any]]] = Field(
        None, max_length=MAX_LIST_ITEMS
    )
    additional_warnings: Optional[str] = Field(None, max_length=MAX_NOTES_LENGTH)


class HITLApprovalRequest(BaseModel):
    """Request model for physician approval/rejection"""

    session_id: str = Field(
        ...,
        min_length=1,
        max_length=MAX_SESSION_ID_LENGTH,
        description="Session ID to approve",
    )
    approved: bool = Field(..., description="True for approve, False for reject")
    physician_notes: Optional[str] = Field(
        None, max_length=MAX_NOTES_LENGTH, description="Physician notes/comments"
    )
    modifications: Optional[HITLModifications] = Field(
        None, description="Any modifications to apply"
    )


class TriageListResponse(BaseModel):
    """Response for list of triages"""

    triages: List[Dict[str, Any]]
    total: int
    page: int
    per_page: int


# ============================================================================
# ENDPOINTS
# ============================================================================


@router.post("/analyze", response_model=AnalyzeResponse)
@limiter.limit("10/minute")  # Rate limit: 10 requests per minute
async def analyze_drug_interaction(
    request: Request,
    data: AnalyzeRequest,
    current_user: Optional[str] = Depends(analysis_creator),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> AnalyzeResponse:
    """
    Analyze drug interactions using LangGraph multi-agent system

    **ENHANCED v2**: Now includes database persistence, rate limiting, and idempotency

    **Rate Limit**: 10 requests/minute per user

    **Idempotency**: Send `Idempotency-Key` header to prevent duplicate jobs on retries.
    If the same key is sent within 1 hour, returns the existing job instead of creating a new one.

    **Flow**:
    1. Check idempotency key (if provided)
    2. Create Triage record in database (if save_to_db=True)
    3. Invoke LangGraph workflow asynchronously
    4. Save Report to database when complete
    5. Return session_id and status
    """
    try:
        # Autenticação/autorização: dependência analysis_creator (usuário ativo
        # com ANALYSIS_CREATE; anônimo só com allow_anonymous_analysis, que é
        # bloqueado em produção). DEBUG nunca amplia a superfície de acesso.

        # A identidade é sempre derivada do JWT. O campo legado user_id do
        # payload jamais pode reatribuir uma análise autenticada.
        effective_user = current_user or "anonymous"

        # Idempotency is opt-in. Automatically hashing a partial clinical
        # payload can collapse two materially different analyses.
        actual_idempotency_key = (
            idempotency_key.strip()[:MAX_NAME_LENGTH] if idempotency_key else None
        )
        # Chamadores anônimos compartilham o id "anonymous": aceitar a chave
        # devolveria a sessão (e a análise) de OUTRO chamador numa colisão.
        if not current_user:
            actual_idempotency_key = None
        if actual_idempotency_key:
            existing_job = await _find_existing_job_by_idempotency_key(
                actual_idempotency_key, effective_user
            )
            if existing_job:
                logger.info(
                    "Returning existing job due to idempotency (job_id=%s)",
                    existing_job.id,
                )
                return AnalyzeResponse(
                    session_id=existing_job.session_id,
                    job_id=str(existing_job.id),
                    triage_id=(
                        str(existing_job.triage_id) if existing_job.triage_id else None
                    ),
                    status=existing_job.status,
                    message="Existing analysis found (idempotent). Check /api/v2/status/{session_id} for results.",
                    created_at=existing_job.created_at,
                )

        # Um único usuário não pode monopolizar a fila (worker sequencial):
        # 10 req/min eram 600 jobs/hora atrás dos quais todos os demais esperavam.
        active_jobs = await _count_active_jobs(effective_user)
        if active_jobs >= MAX_ACTIVE_JOBS_PER_USER:
            raise HTTPException(
                status_code=429,
                detail=(
                    "Too many analyses in progress. Wait for the current ones "
                    "to finish before submitting more."
                ),
                headers={"Retry-After": "30"},
            )

        # LGPD: avoid logging raw medication/patient details; keep session correlation
        logger.info("New analysis request (user=%s)", effective_user)

        orchestrator = get_orchestrator()
        session_id = str(uuid.uuid4())

        # Create Triage in database using orchestrator
        triage_id = await orchestrator.create_triage(
            patient_data=data.patient_data.model_dump(),
            medication=data.medication,
            user_id=effective_user if effective_user != "anonymous" else "anonymous",
            notes=data.notes,
            save_to_db=data.save_to_db,
        )

        # Create durable job for worker execution (include idempotency key in payload)
        job_id = await orchestrator.create_analysis_job(
            session_id=session_id,
            triage_id=triage_id,
            user_id=effective_user,
            medication=data.medication,
            patient_data=data.patient_data.model_dump(),
            notes=data.notes,
            idempotency_key=actual_idempotency_key,
        )

        # Return immediate response
        return AnalyzeResponse(
            session_id=session_id,
            job_id=job_id,
            triage_id=triage_id,
            status="pending",
            message="Analysis started. Check /api/v2/status/{session_id} for results.",
            created_at=datetime.now(),
        )

    except HTTPException:
        raise
    except Exception:
        logger.exception("Failed to start analysis")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/status/{session_id}", response_model=AnalyzeResponse)
@limiter.limit(
    "120/minute"
)  # Polling endpoint (leitura barata): frontend consulta a cada 3s
async def get_analysis_status(
    request: Request,
    session_id: str,
    current_user: Optional[str] = Depends(analysis_reader),
) -> AnalyzeResponse:
    """
    Get current status of analysis

    **PATTERN**: Stateful checkpoint retrieval
    **Rate Limit**: 30 requests/minute per user

    Returns analysis results if completed, or current status if still running
    """
    try:
        # Autenticação/autorização: dependência analysis_reader.
        if len(session_id) > MAX_SESSION_ID_LENGTH:
            raise HTTPException(status_code=404, detail="Session not found")

        orchestrator = get_orchestrator()
        job = await orchestrator.get_job_by_session(session_id)
        if not job:
            raise HTTPException(status_code=404, detail="Session not found")

        effective_user = current_user or "anonymous"
        if job.user_id and job.user_id != effective_user:
            raise HTTPException(status_code=403, detail="Access denied")

        # Authorization against the persisted clinical record, when present.
        if job.triage_id:
            with get_db_context() as db:
                triage = db.query(Triage).filter(Triage.id == job.triage_id).first()
                if triage and triage.user_id and triage.user_id != effective_user:
                    raise HTTPException(status_code=403, detail="Access denied")

        result = job.state or {}

        # Build structured recommendations if available
        structured_recs = None
        raw_structured = result.get("structured_recommendations", {})
        if raw_structured:
            structured_recs = StructuredRecommendations(
                header=raw_structured.get("header", ""),
                immediate_actions=raw_structured.get("immediate_actions", []),
                monitoring_required=raw_structured.get("monitoring_required", []),
                laboratory_tests=raw_structured.get("laboratory_tests", []),
                patient_alerts=raw_structured.get("patient_alerts", []),
                alternatives=raw_structured.get("alternatives", []),
                follow_up=raw_structured.get("follow_up", []),
                patient_counseling=raw_structured.get("patient_counseling", []),
            )

        # Compute calibrated accuracy_score (2026-01-14)
        # Uses confidence_score + anamnesis completeness + critique level + refinements
        raw_confidence, accuracy_score = _calibrated_accuracy(result, job)

        # Build response with new fields
        response = AnalyzeResponse(
            session_id=session_id,
            job_id=str(job.id),
            triage_id=result.get("triage_id"),
            report_id=result.get("report_id"),
            status=str(job.status or result.get("status", "unknown")),
            risk_level=serialize_risk_level(result.get("risk_level")),
            confidence_score=raw_confidence,
            accuracy_score=accuracy_score,  # Calibrated metric for UI
            risk_score=result.get("risk_score"),
            patient_risk_factors=result.get("patient_risk_factors", []),
            # Findings
            interactions=result.get("interactions", []),
            contraindications=result.get("contraindications", []),
            # Recommendations
            dosage_adjustments=result.get("dosage_adjustments", []),
            adverse_reactions=result.get("adverse_reactions", []),
            evidence_links=result.get("evidence_links", []),
            # NEW: Structured recommendations
            structured_recommendations=structured_recs,
            # HITL
            requires_human_review=result.get("requires_human_review", False),
            escalation_reasons=result.get("escalation_reasons", []),
            final_report=result.get("final_report", {}),
        )

        return response

    except HTTPException:
        raise
    except Exception:
        logger.exception("Status check failed")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/hitl/approve", response_model=AnalyzeResponse)
@limiter.limit("20/minute")
async def approve_analysis(
    request: Request,
    data: HITLApprovalRequest,
    current_user: str = Depends(can_approve_analysis),
) -> AnalyzeResponse:
    """
    Authorized clinical reviewer approves or rejects analysis (HITL continuation)

    **PATTERN**: Interrupt resume
    **Rate Limit**: 20 requests/minute per user

    Flow:
    1. Load checkpointed state
    2. Add human feedback to state
    3. Resume graph execution from HITL node
    4. Return final results
    """
    try:
        if not get_settings().enable_hitl:
            raise HTTPException(status_code=410, detail="HITL is disabled")

        logger.info(f"HITL decision from {current_user} for session: {data.session_id}")
        logger.info(f"   Decision: {'APPROVED' if data.approved else 'REJECTED'}")

        final_status = "completed" if data.approved else "rejected"
        modifications = (
            data.modifications.model_dump(exclude_none=True)
            if data.modifications
            else {}
        )

        # Decisão ATÔMICA: uma única transação com lock de linha no job.
        # Antes o status era lido sem lock e gravado em outra transação — duas
        # decisões concorrentes (aprovar × rejeitar) passavam ambas, gerando
        # duas revisões e "última gravação vence". A revisão também só era
        # registrada quando havia triagem (save_to_db=true).
        with get_db_context() as db:
            job = (
                db.query(AnalysisJob)
                .filter(AnalysisJob.session_id == data.session_id)
                .with_for_update()
                .first()
            )
            if not job:
                raise HTTPException(
                    status_code=404, detail=f"Session {data.session_id} not found"
                )
            if str(job.status) != "awaiting_review":
                raise HTTPException(
                    status_code=400,
                    detail=f"Session {data.session_id} is not awaiting human review",
                )

            state_values = dict(job.state or {})
            job_id = str(job.id)
            job_snapshot = SimpleNamespace(payload=dict(job.payload or {}))

            # Prepare human feedback
            human_feedback = {
                "approved": data.approved,
                "notes": data.physician_notes or "",
                "modifications": modifications,
                "timestamp": datetime.now().isoformat(),
                "reviewer_id": current_user,
            }
            updated_state = {**state_values, "human_feedback": human_feedback}

            # Apply HITL feedback + finalize directly on the SAVED state.
            # The graph has no checkpointer (state lives in AnalysisJob), so
            # re-invoking it with the full state would re-run the entire
            # pipeline from START, recomputing results non-deterministically
            # and losing report_id / evidence_links from the original run.
            hitl_agent = create_hitl_agent()
            hitl_updates = hitl_agent.process(updated_state)
            if hitl_updates.get("status") == "error":
                # Não finaliza um laudo se o feedback não pôde ser aplicado.
                raise RuntimeError("HITL feedback could not be applied")
            result: Dict[str, Any] = dict(
                finalize_report({**updated_state, **hitl_updates})
            )
            result["status"] = final_status
            result["requires_human_review"] = False

            triage_id = result.get("triage_id") or (
                str(job.triage_id) if job.triage_id else None
            )
            if triage_id:
                db_triage = db.query(Triage).filter(Triage.id == triage_id).first()
                if db_triage:
                    db_triage.status = final_status

                report = (
                    db.query(Report)
                    .filter(Report.triage_id == triage_id)
                    .order_by(Report.created_at.desc())
                    .first()
                )
                if report:
                    report.is_final = True
                    report.confidence_score = result.get("confidence_score", 0.0)
                    report.status = "final" if data.approved else "rejected"
                    if modifications.get("risk_level"):
                        report.risk_level = modifications["risk_level"]
                    # Defensive: never lose report_id in the response
                    if not result.get("report_id"):
                        result["report_id"] = str(report.id)

            # Registro da decisão: SEMPRE, com ou sem triagem persistida.
            db.add(
                HITLReview(
                    session_id=data.session_id,
                    job_id=job.id,
                    triage_id=triage_id,
                    reviewer_id=current_user,
                    approved=bool(data.approved),
                    physician_notes=data.physician_notes,
                    modifications=modifications,
                )
            )

            job.status = final_status
            job.state = _json_serialize_state(result)
            job.finished_at = datetime.now(timezone.utc)
            db.commit()

        await audit_logger.log(
            (
                AuditEventType.HITL_APPROVE
                if data.approved
                else AuditEventType.HITL_REJECT
            ),
            f"hitl_{'approved' if data.approved else 'rejected'}",
            severity=AuditSeverity.INFO if data.approved else AuditSeverity.WARNING,
            user_id=current_user,
            resource_type="analysis",
            resource_id=data.session_id,
            details={
                "triage_id": triage_id,
                "modified_fields": sorted(modifications),
                "notes_provided": bool(data.physician_notes),
            },
        )

        # Build response
        raw_confidence, accuracy_score = _calibrated_accuracy(result, job_snapshot)
        response = AnalyzeResponse(
            session_id=data.session_id,
            job_id=job_id,
            triage_id=triage_id,
            report_id=result.get("report_id"),
            status=final_status,
            risk_level=serialize_risk_level(result.get("risk_level")),
            confidence_score=raw_confidence,
            accuracy_score=accuracy_score,  # Calibrated metric for UI
            risk_score=result.get("risk_score"),
            interactions=result.get("interactions", []),
            contraindications=result.get("contraindications", []),
            dosage_adjustments=result.get("dosage_adjustments", []),
            adverse_reactions=result.get("adverse_reactions", []),
            evidence_links=result.get("evidence_links", []),
            final_report=result.get("final_report", {}),
            message=f"Analysis {'approved' if data.approved else 'rejected'} by reviewer {current_user}.",
        )

        logger.info(f"   HITL completed: {response.status}")

        return response

    except HTTPException:
        raise
    except Exception:
        logger.exception("HITL approval failed")
        raise HTTPException(status_code=500, detail="Internal server error")


# ============================================================================
# FILA DE REVISÃO HUMANA
# ============================================================================

# Limite de achados por caso na listagem (o laudo completo volta no /approve).
MAX_QUEUE_FINDINGS = 50

_PATIENT_REVIEW_FIELDS = (
    "age",
    "weight",
    "height",
    "sex",
    "pregnant",
    "lactating",
    "conditions",
    "current_medications",
    "allergies",
    "renal_function",
    "creatinine",
    "gfr",
    "renal_stage",
    "hepatic_function",
    "child_pugh",
    "previous_adverse_reactions",
)


def _review_package(job: AnalysisJob, reviewer_id: str) -> Dict[str, Any]:
    """Conteúdo clínico de um caso pendente, para o revisor decidir."""
    state: Dict[str, Any] = dict(job.state or {})
    payload: Dict[str, Any] = dict(job.payload or {})
    patient = state.get("patient_data") or payload.get("patient_data") or {}
    created_at = job.created_at
    waiting_seconds = None
    if created_at is not None:
        reference = (
            datetime.now(timezone.utc) if created_at.tzinfo else datetime.utcnow()
        )
        waiting_seconds = max(0, int((reference - created_at).total_seconds()))

    return {
        "session_id": job.session_id,
        "job_id": str(job.id),
        "triage_id": str(job.triage_id) if job.triage_id else None,
        "requested_by": job.user_id,
        "submitted_by_me": bool(job.user_id) and job.user_id == reviewer_id,
        "created_at": created_at.isoformat() if created_at else None,
        "waiting_seconds": waiting_seconds,
        "medication": payload.get("medication") or state.get("medication_text"),
        "notes": payload.get("notes"),
        "patient": {
            key: patient.get(key) for key in _PATIENT_REVIEW_FIELDS if key in patient
        },
        "risk_level": serialize_risk_level(state.get("risk_level")),
        "risk_score": state.get("risk_score"),
        "confidence_score": state.get("confidence_score"),
        "partial_analysis": bool(
            (state.get("analysis_metadata") or {}).get("partial_analysis")
        ),
        "escalation_reasons": list(state.get("escalation_reasons") or []),
        "interactions": list(state.get("interactions") or [])[:MAX_QUEUE_FINDINGS],
        "contraindications": list(state.get("contraindications") or [])[
            :MAX_QUEUE_FINDINGS
        ],
        "structured_recommendations": state.get("structured_recommendations") or None,
    }


@router.get("/hitl/queue")
@limiter.limit("30/minute")
async def hitl_review_queue(
    request: Request,
    page: int = Query(1, ge=1, le=100_000),
    # Teto de 25: a lista de sessões exibidas precisa caber inteira no registro
    # de auditoria (audit_logs.details, 2000 caracteres).
    per_page: int = Query(20, ge=1, le=25),
    current_user: str = Depends(can_approve_analysis),
) -> Dict[str, Any]:
    """
    Fila de revisão humana: TODOS os casos aguardando revisão, com o conteúdo
    clínico necessário para decidir.

    **Acesso**: apenas papéis com ``analysis:approve`` (farmacêutico, médico,
    admin). É a única rota em que um usuário lê a análise de outro — e somente
    enquanto ela está ``awaiting_review``. Cada leitura gera evento de auditoria
    com os casos exibidos.

    Antes desta rota a tela de revisão listava ``/triages`` (só os casos do
    próprio usuário) e ``/status`` responde 403 para não-donos: um caso crítico
    enviado por outra pessoa nunca chegava a um revisor.

    Ordenação: risco (crítico primeiro) e, dentro do risco, o mais antigo.
    """
    if not get_settings().enable_hitl:
        raise HTTPException(status_code=410, detail="HITL is disabled")

    try:
        risk = AnalysisJob.state["risk_level"].as_string()
        risk_rank = case(
            (risk == "critical", 0),
            (risk == "high", 1),
            (risk == "medium", 2),
            (risk == "low", 3),
            else_=4,
        )
        with get_db_context() as db:
            query = db.query(AnalysisJob).filter(
                AnalysisJob.status == "awaiting_review",
                AnalysisJob.is_deleted.isnot(True),
            )
            total = query.count()
            jobs = (
                query.order_by(risk_rank, AnalysisJob.created_at.asc())
                .offset((page - 1) * per_page)
                .limit(per_page)
                .all()
            )
            items = [_review_package(job, current_user) for job in jobs]
    except HTTPException:
        raise
    except Exception:
        logger.exception("Failed to load HITL review queue")
        raise HTTPException(status_code=500, detail="Internal server error")

    # LGPD: leitura de dados clínicos de terceiros é sempre rastreável.
    await audit_logger.log(
        AuditEventType.DATA_READ,
        "hitl_queue_viewed",
        user_id=current_user,
        resource_type="hitl_queue",
        details={
            "sessions": [item["session_id"] for item in items],
            "others": sum(1 for item in items if not item["submitted_by_me"]),
            "page": page,
        },
    )

    return {"total": total, "page": page, "per_page": per_page, "items": items}


@router.get("/triages", response_model=TriageListResponse)
@limiter.limit("30/minute")
async def list_triages(
    request: Request,
    page: int = Query(1, ge=1, le=100_000),
    per_page: int = Query(20, ge=1, le=100),
    status: Optional[str] = Query(None, max_length=32),
    current_user: str = Depends(analysis_reader_required),
) -> TriageListResponse:
    """
    List triages for current user

    **Rate Limit**: 30 requests/minute

    Supports pagination and filtering by status
    """
    try:
        with get_db_context() as db:
            # Registros com soft delete (retenção LGPD) não são mais servidos.
            query = db.query(Triage).filter(
                Triage.user_id == current_user, Triage.is_deleted.isnot(True)
            )

            if status:
                query = query.filter(Triage.status == status)

            total = query.count()

            triages = (
                query.order_by(Triage.created_at.desc())
                .offset((page - 1) * per_page)
                .limit(per_page)
                .all()
            )

            triages_data = [
                {
                    "id": str(t.id),
                    # Triage.job_id stores the LangGraph session_id (set in
                    # create_analysis_job); exposed so the HITL UI can call
                    # POST /hitl/approve which requires session_id.
                    "session_id": t.job_id,
                    "status": t.status,
                    "age": t.age,
                    "weight": t.weight,
                    "meds_in_use": t.meds_in_use,
                    "created_at": t.created_at.isoformat() if t.created_at else None,
                }
                for t in triages
            ]

            return TriageListResponse(
                triages=triages_data,
                total=total,
                page=page,
                per_page=per_page,
            )

    except Exception:
        logger.exception("Failed to list triages")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/triages/{triage_id}/report")
@limiter.limit("30/minute")
async def get_triage_report(
    request: Request,
    triage_id: UUID,
    current_user: str = Depends(analysis_reader_required),
):
    """
    Get report for a specific triage

    **Rate Limit**: 30 requests/minute
    """
    try:
        with get_db_context() as db:
            triage = (
                db.query(Triage)
                .filter(Triage.id == triage_id, Triage.is_deleted.isnot(True))
                .first()
            )

            if not triage:
                raise HTTPException(status_code=404, detail="Triage not found")

            if triage.user_id != current_user:
                raise HTTPException(status_code=403, detail="Access denied")

            report = (
                db.query(Report)
                .filter(Report.triage_id == triage_id, Report.is_deleted.isnot(True))
                .order_by(Report.created_at.desc())
                .first()
            )

            if not report:
                raise HTTPException(status_code=404, detail="Report not found")

            return {
                "triage_id": str(report.triage_id),
                "risk_level": serialize_risk_level(report.risk_level),
                "contraindications": report.contraindications,
                "interactions": report.interactions,
                "dosage_adjustments": report.dosage_adjustments,
                "adverse_reactions": report.adverse_reactions,
                "evidence_links": report.evidence_links,
                "confidence_score": report.confidence_score,
                "is_final": report.is_final,
                "created_at": report.created_at.isoformat(),
            }

    except HTTPException:
        raise
    except Exception:
        logger.exception("Failed to get report")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/health")
async def health_check():
    """
    Health check endpoint for v2 API

    Returns LangGraph system status and configuration
    """
    try:
        lg_settings = get_settings()

        response = {
            "status": "healthy",
            "version": app_settings.app_version,
            "features": {
                "database_persistence": True,
                "rate_limiting": True,
                "jwt_authentication": True,
                "hitl_workflow": bool(lg_settings.enable_hitl),
            },
            "model": lg_settings.effective_model_name,
            "hitl_enabled": lg_settings.enable_hitl,
            "safety_guardrails": lg_settings.enable_safety_guardrails,
            "max_reflection_cycles": lg_settings.max_reflection_cycles,
        }
        if not app_settings.is_production:
            response["ollama_url"] = lg_settings.effective_ollama_url
        return response

    except Exception:
        logger.exception("Health check failed")
        return {"status": "unhealthy", "error": "Internal server error"}
