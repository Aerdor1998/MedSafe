"""Regressão: LLM indisponível nunca pode liberar prescrição sem revisão humana."""

import logging
from unittest.mock import MagicMock, patch

from backend.app.utils.logging_config import AgentLogger


def test_agent_logger_error_accepts_exc_info_true():
    log = AgentLogger("test", logging.getLogger("t"))
    log.logger.handle = MagicMock()
    try:
        raise ValueError("boom")
    except ValueError:
        log.error("falhou", exc_info=True)  # antes: TypeError em makeRecord
    record = log.logger.handle.call_args[0][0]
    assert record.exc_info is not None and record.exc_info[0] is ValueError


def test_agent_logger_error_exc_info_true_without_exception():
    log = AgentLogger("test", logging.getLogger("t"))
    log.logger.handle = MagicMock()
    log.error("sem exceção ativa", exc_info=True)
    assert log.logger.handle.call_args[0][0].exc_info is None


@patch("backend.app.langgraph_agents.clinical_agent.get_interaction_service")
@patch("backend.app.langgraph_agents.clinical_agent.get_rules_engine")
@patch("backend.app.langgraph_agents.clinical_agent.get_vector_store")
@patch("backend.app.langgraph_agents.base_agent.ChatOllama")
def test_llm_failure_forces_human_review(mock_ollama, mock_vs, mock_rules, mock_int):
    from backend.app.langgraph_agents.clinical_agent import ClinicalAgent

    mock_ollama.return_value = MagicMock()
    mock_vs.return_value = None
    mock_rules.return_value = MagicMock()
    mock_int.return_value = MagicMock()
    agent = ClinicalAgent()
    agent._run_openfda_sync = MagicMock(return_value=[])
    agent._get_rag_evidence = MagicMock(return_value="")
    # Sem interações conhecidas: cenário onde o fallback dizia "baixo risco"
    agent.interaction_service.check_interactions = MagicMock(return_value=[])
    agent.rules_engine.evaluate = MagicMock(return_value=[])
    agent.rules_engine.check_escalation_needed = MagicMock(return_value=(False, []))
    agent._generate_recommendations = MagicMock(
        side_effect=ConnectionError("Ollama down")
    )

    state = {
        "medication_text": "varfarina, amiodarona",
        "medications": ["varfarina", "amiodarona"],
        "patient_data": {"age": 70},
        "interactions": [],
        "contraindications": [],
        "analysis_metadata": {},
    }
    result = agent.process(state)

    assert result["requires_human_review"] is True
    assert result["status"] == "analyzed_partial"
    assert any("LLM indisponível" in r for r in result["escalation_reasons"])
    meta = result.get("analysis_metadata", {})
    assert meta.get("fallback_triggered") is True
    assert meta.get("partial_analysis") is True
    # Risco "baixo" parcial não pode sair com liberação de prescrição
    structured = result["structured_recommendations"]
    assert structured["header"] == "ANALISE INCOMPLETA - AGUARDA REVISAO HUMANA"
    assert "Pode ser prescrito normalmente" not in structured["immediate_actions"]


@patch("backend.app.langgraph_agents.clinical_agent.get_interaction_service")
@patch("backend.app.langgraph_agents.clinical_agent.get_rules_engine")
@patch("backend.app.langgraph_agents.clinical_agent.get_vector_store")
@patch("backend.app.langgraph_agents.base_agent.ChatOllama")
def test_deterministic_analysis_crash_never_reports_clean_low_risk(
    mock_ollama, mock_vs, mock_rules, mock_int
):
    """Banco fora na busca de interações: antes saía LOW + sem revisão + 'analyzed'."""
    from backend.app.langgraph_agents.clinical_agent import ClinicalAgent
    from backend.app.langgraph_agents.state import RiskLevel

    mock_ollama.return_value = MagicMock()
    mock_vs.return_value = None
    mock_rules.return_value = MagicMock()
    mock_int.return_value = MagicMock()
    agent = ClinicalAgent()
    agent._analyze_interactions = MagicMock(side_effect=RuntimeError("db down"))
    agent._generate_recommendations = MagicMock()

    state = {
        "medication_text": "varfarina",
        "patient_data": {"age": 70, "current_medications": ["AAS"]},
        "interactions": [],
        "contraindications": [],
    }
    result = agent.process(state)

    assert result["risk_level"] == RiskLevel.LOW  # nada foi encontrado...
    assert result["requires_human_review"] is True  # ...mas nunca é liberado
    assert result["status"] == "analyzed_partial"
    assert result["confidence_score"] <= 0.3
    assert any("Falha interna" in r for r in result["escalation_reasons"])
    assert result["analysis_metadata"]["partial_analysis"] is True
    assert result["structured_recommendations"]["header"] == (
        "ANALISE INCOMPLETA - AGUARDA REVISAO HUMANA"
    )
    agent._generate_recommendations.assert_not_called()


class TestSafetyNodeFailsafe:
    """apply_safety_failsafe: o nó de segurança nunca "falha aberto"."""

    @staticmethod
    def _state(**overrides):
        from backend.app.langgraph_agents.state import RiskLevel

        state = {
            "risk_level": RiskLevel.LOW,
            "requires_human_review": False,
            "escalation_reasons": [],
            "structured_recommendations": {
                "header": "INTERACAO DE BAIXO RISCO",
                "immediate_actions": ["Pode ser prescrito normalmente"],
                "monitoring_required": ["Acompanhamento de rotina"],
            },
        }
        state.update(overrides)
        return state

    def test_safety_agent_error_forces_human_review(self):
        from backend.app.langgraph_agents.graph import apply_safety_failsafe
        from backend.app.langgraph_agents.state import SafetyClassification

        merged = apply_safety_failsafe(
            self._state(), {"error": "SafetyAgent error: boom", "status": "error"}
        )

        assert merged["requires_human_review"] is True
        assert merged["safety_classification"] == SafetyClassification.NEEDS_REVIEW
        assert merged["status"] == "needs_review"
        assert any("validação de segurança" in r for r in merged["escalation_reasons"])
        assert merged["structured_recommendations"]["header"] == (
            "ANALISE INCOMPLETA - AGUARDA REVISAO HUMANA"
        )

    def test_low_risk_pending_review_drops_prescribe_normally(self):
        from backend.app.langgraph_agents.graph import apply_safety_failsafe

        merged = apply_safety_failsafe(
            self._state(),
            {"requires_human_review": True, "status": "needs_review"},
        )

        structured = merged["structured_recommendations"]
        assert structured["header"] == "BAIXO RISCO APARENTE - AGUARDA REVISAO HUMANA"
        assert "Pode ser prescrito normalmente" not in structured["immediate_actions"]
        # monitoramento já gerado é preservado
        assert structured["monitoring_required"] == ["Acompanhamento de rotina"]

    def test_low_risk_from_serialized_state_is_also_covered(self):
        from backend.app.langgraph_agents.graph import apply_safety_failsafe

        merged = apply_safety_failsafe(
            self._state(risk_level="low"), {"requires_human_review": True}
        )

        assert (
            "AGUARDA REVISAO HUMANA" in merged["structured_recommendations"]["header"]
        )

    def test_clean_low_risk_is_left_untouched(self):
        from backend.app.langgraph_agents.graph import apply_safety_failsafe

        merged = apply_safety_failsafe(
            self._state(),
            {"requires_human_review": False, "status": "safety_validated"},
        )

        assert merged["requires_human_review"] is False
        assert merged["structured_recommendations"]["header"] == (
            "INTERACAO DE BAIXO RISCO"
        )

    def test_high_risk_recommendations_are_not_rewritten(self):
        from backend.app.langgraph_agents.graph import apply_safety_failsafe
        from backend.app.langgraph_agents.state import RiskLevel

        state = self._state(
            risk_level=RiskLevel.CRITICAL,
            structured_recommendations={"header": "ALERTA CRITICO"},
        )
        merged = apply_safety_failsafe(state, {"requires_human_review": True})

        assert merged["structured_recommendations"] == {"header": "ALERTA CRITICO"}


class TestReflectionFailsafe:
    def test_reflection_error_stops_the_loop_and_forces_review(self):
        """Antes: needs_refinement herdado mantinha o grafo em laço."""
        from backend.app.langgraph_agents.graph import apply_reflection_failsafe

        state = {
            "needs_refinement": True,
            "refinement_count": 1,
            "escalation_reasons": [],
        }
        merged = apply_reflection_failsafe(
            state, {"error": "ReflectionAgent error: timeout", "status": "error"}
        )

        assert merged["needs_refinement"] is False
        assert merged["refinement_count"] == 1
        assert merged["requires_human_review"] is True
        assert any("autocrítica" in r for r in merged["escalation_reasons"])

    def test_normal_refinement_increments_the_counter(self):
        from backend.app.langgraph_agents.graph import apply_reflection_failsafe

        merged = apply_reflection_failsafe(
            {"refinement_count": 1}, {"needs_refinement": True}
        )

        assert merged["refinement_count"] == 2
        assert merged["needs_refinement"] is True


class TestRecommendationsFollowFinalRisk:
    def test_recommendations_are_regenerated_for_the_final_risk(self):
        """Risco elevado pelo Safety não pode sair com o texto de baixo risco."""
        from backend.app.langgraph_agents.graph import apply_safety_failsafe
        from backend.app.langgraph_agents.state import RiskLevel

        seen = {}

        def regenerate(state):
            seen["risk"] = state["risk_level"]
            return {"header": f"GERADO PARA {state['risk_level'].value}"}

        state = {
            "risk_level": RiskLevel.LOW,
            "structured_recommendations": {
                "header": "BAIXO RISCO NAS BASES CONSULTADAS"
            },
        }
        merged = apply_safety_failsafe(
            state,
            {"risk_level": RiskLevel.HIGH, "requires_human_review": True},
            regenerate=regenerate,
        )

        assert seen["risk"] == RiskLevel.HIGH
        assert merged["structured_recommendations"] == {"header": "GERADO PARA high"}

    def test_regeneration_failure_keeps_previous_recommendations(self):
        from backend.app.langgraph_agents.graph import apply_safety_failsafe
        from backend.app.langgraph_agents.state import RiskLevel

        def broken(_state):
            raise RuntimeError("boom")

        state = {
            "risk_level": RiskLevel.HIGH,
            "structured_recommendations": {"header": "ALERTA ALTO"},
        }
        merged = apply_safety_failsafe(state, {}, regenerate=broken)

        assert merged["structured_recommendations"] == {"header": "ALERTA ALTO"}

    def test_unresolved_critique_forces_review(self):
        from backend.app.langgraph_agents.graph import apply_safety_failsafe
        from backend.app.langgraph_agents.state import CritiqueLevel, RiskLevel

        state = {
            "risk_level": RiskLevel.MEDIUM,
            "critique_level": CritiqueLevel.CRITICAL,
            "requires_human_review": False,
            "escalation_reasons": [],
        }
        merged = apply_safety_failsafe(state, {"requires_human_review": False})

        assert merged["requires_human_review"] is True
        assert any("Autocrítica" in r for r in merged["escalation_reasons"])

    def test_low_template_no_longer_clears_the_prescription(self):
        from backend.app.services.clinical_rules import RECOMMENDATION_TEMPLATES

        low = RECOMMENDATION_TEMPLATES["low"]
        assert "Pode ser prescrito normalmente" not in low["actions"]


def test_hitl_is_enabled_by_default(monkeypatch):
    """Default antigo (False) finalizava casos críticos sem fila de revisão."""
    from backend.app.langgraph_agents.config import LangGraphSettings

    monkeypatch.delenv("MEDSAFE_ENABLE_HITL", raising=False)

    assert LangGraphSettings().enable_hitl is True


@patch("backend.app.langgraph_agents.clinical_agent.get_interaction_service")
@patch("backend.app.langgraph_agents.clinical_agent.get_rules_engine")
@patch("backend.app.langgraph_agents.clinical_agent.get_vector_store")
@patch("backend.app.langgraph_agents.base_agent.ChatOllama")
def test_unparseable_llm_deliberation_is_a_partial_analysis(
    mock_ollama, mock_vs, mock_rules, mock_int
):
    """JSON inválido 2x: antes seguia como 'analyzed', sem revisão."""
    from backend.app.langgraph_agents.clinical_agent import ClinicalAgent

    mock_ollama.return_value = MagicMock()
    mock_vs.return_value = None
    mock_rules.return_value = MagicMock()
    mock_int.return_value = MagicMock()
    agent = ClinicalAgent()
    agent._run_openfda_sync = MagicMock(return_value=[])
    agent._get_rag_evidence = MagicMock(return_value="")
    agent.interaction_service.check_interactions = MagicMock(return_value=[])
    agent.interaction_service.analyze_contraindications = MagicMock(return_value=[])
    agent.rules_engine.check_escalation_needed = MagicMock(return_value=(False, []))
    agent._find_unidentified_drugs = MagicMock(return_value=[])
    agent.invoke_llm = MagicMock(return_value="isto não é JSON")

    result = agent.process(
        {
            "medication_text": "dipirona",
            "patient_data": {"age": 40},
            "interactions": [],
            "contraindications": [],
        }
    )

    assert agent.invoke_llm.call_count == 2  # tentativa + retry único
    assert result["status"] == "analyzed_partial"
    assert result["requires_human_review"] is True


@patch("backend.app.langgraph_agents.clinical_agent.get_interaction_service")
@patch("backend.app.langgraph_agents.clinical_agent.get_rules_engine")
@patch("backend.app.langgraph_agents.clinical_agent.get_vector_store")
@patch("backend.app.langgraph_agents.base_agent.ChatOllama")
def test_unidentified_guardrail_covers_current_medications(
    mock_ollama, mock_vs, mock_rules, mock_int
):
    """Antes só o medicamento novo era verificado."""
    from backend.app.langgraph_agents.clinical_agent import ClinicalAgent

    mock_ollama.return_value = MagicMock()
    mock_vs.return_value = None
    mock_rules.return_value = MagicMock()
    mock_int.return_value = MagicMock()
    agent = ClinicalAgent()
    known = {"dipirona", "varfarina"}
    with patch.object(
        ClinicalAgent, "_is_identified_drug", staticmethod(lambda name: name in known)
    ):
        unidentified = agent._find_unidentified_drugs(
            "dipirona 500mg", ["varfarina sódica 5mg 1x/dia", "remedio-misterioso"]
        )

    assert unidentified == ["remedio-misterioso"]
