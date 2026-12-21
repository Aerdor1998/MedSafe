"""Regras determinísticas ligadas ao paciente (auditoria 2026-12).

Cada caso aqui era um falso-negativo real: saía "baixo risco, sem revisão".
"""

import pytest

from backend.app.services import patient_safety_rules as rules
from backend.app.services.drug_interactions import get_interaction_service

# Mapa mínimo PT -> canônico, no lugar do identificador híbrido.
_CANONICAL = {
    "amoxicilina": "amoxicillin",
    "dipirona": "metamizole",
    "ibuprofeno": "ibuprofen",
    "cefalexina": "cephalexin",
    "aas": "acetylsalicylic acid",
}


def _normalize(name: str) -> str:
    return _CANONICAL.get(rules.fold(name), name)


def _allergy(drug: str, *allergies: str):
    return rules.allergy_contraindications(
        drug_name=drug,
        drug_canonical=_normalize(drug),
        allergies=list(allergies),
        normalize=_normalize,
    )


class TestTextHelpers:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("varfarina sódica 5mg 1x/dia", "varfarina"),
            ("cloridrato de sertralina", "sertralina"),
            ("losartana potássica", "losartana"),
            ("maleato de enalapril 10 mg", "enalapril"),
            ("metformina 850", "metformina"),
            ("dipirona 20 gotas", "dipirona"),
            ("ibuprofeno 600mg de 8 em 8 horas", "ibuprofeno"),
            ("dipirona (edema de glote)", "dipirona"),
            ("Amoxicilina", "amoxicilina"),
        ],
    )
    def test_clean_drug_term(self, raw, expected):
        assert rules.clean_drug_term(raw) == expected

    def test_clean_drug_term_never_returns_empty_for_real_input(self):
        assert rules.clean_drug_term("500mg") == "500mg"
        assert rules.clean_drug_term("  ") == ""

    def test_split_medications_uses_one_separator_set(self):
        assert rules.split_medications("varfarina + aspirina; dipirona,\nAAS") == [
            "varfarina",
            "aspirina",
            "dipirona",
            "AAS",
        ]

    def test_contains_term_is_not_substring(self):
        assert rules.contains_term("doenca renal cronica", "renal") is True
        assert rules.contains_term("insuficiencia adrenal", "renal") is False


class TestAllergy:
    def test_same_drug_with_annotation(self):
        (found,) = _allergy("dipirona", "dipirona (edema de glote)")

        assert found["type"] == "Alergia Conhecida"
        assert found["severity"] == "critical"

    def test_class_named_by_the_patient_blocks_a_member(self):
        (found,) = _allergy("amoxicilina", "penicilina")

        assert found["type"] == "Alergia - Mesma Classe Farmacológica"
        assert found["severity"] == "critical"

    def test_class_alias_blocks_a_member(self):
        (found,) = _allergy("ibuprofeno", "AINEs")

        assert found["severity"] == "critical"
        assert "AINEs" in found["description"]

    def test_member_allergy_blocks_another_member_of_the_class(self):
        (found,) = _allergy("ibuprofeno", "AAS")

        assert found["type"] == "Alergia - Mesma Classe Farmacológica"

    def test_beta_lactam_cross_reactivity_is_flagged_high(self):
        (found,) = _allergy("cefalexina", "penicilina")

        assert found["type"] == "Alergia - Possível Reatividade Cruzada"
        assert found["severity"] == "high"

    def test_unrelated_allergy_does_not_block(self):
        assert _allergy("dipirona", "penicilina") == []
        assert _allergy("amoxicilina", "") == []

    def test_unresolved_allergies(self):
        known = {"dipirona"}
        unresolved = rules.unresolved_allergies(
            ["látex", "nega alergias", "penicilina", "dipirona", "xyzabc", ""],
            is_identified=lambda name: name in known,
        )

        assert unresolved == ["xyzabc"]


class TestPregnancyText:
    @pytest.mark.parametrize(
        "conditions",
        [
            ["gestante"],
            ["Gestação 12 semanas"],
            ["gestacao"],
            ["GRAVIDA"],
            ["pregnancy"],
        ],
    )
    def test_current_pregnancy_is_detected(self, conditions):
        assert rules.mentions_pregnancy(conditions) is True

    @pytest.mark.parametrize(
        "conditions",
        [[], ["hipertensão"], ["nega gestação"], ["sem gravidez"], ["não gestante"]],
    )
    def test_absent_or_negated(self, conditions):
        assert rules.mentions_pregnancy(conditions) is False


class TestPopulationRules:
    def _one(self, drug, canonical, **patient):
        return rules.population_contraindications(drug, canonical, patient)

    def test_child_with_aspirin(self):
        (found,) = self._one("AAS", "acetylsalicylic acid", age=5)

        assert found["type"] == "Contraindicação por População"
        assert found["severity"] == "high"

    def test_infant_age_zero_is_pediatric(self):
        (found,) = self._one("ciprofloxacino", "ciprofloxacin", age=0)

        assert "crianças" in found["description"]

    def test_elderly_beers_list_is_medium(self):
        (found,) = self._one("diazepam", "diazepam", age=80)

        assert found["severity"] == "medium"

    @pytest.mark.parametrize(
        "patient",
        [
            {"gfr": 20},
            {"renal_stage": "G4"},
            {"renal_function": "insuficiência grave"},
            {"conditions": ["DRC"]},
            {"conditions": ["Insuficiencia renal cronica"]},
            {"conditions": ["hemodiálise"]},
        ],
    )
    def test_renal_impairment_blocks_metformin(self, patient):
        (found,) = self._one("metformina", "metformin", age=60, **patient)

        assert found["severity"] == "high"
        assert "renal" in found["description"]

    def test_normal_renal_function_does_not_alert(self):
        assert self._one("metformina", "metformin", age=60, gfr=95) == []
        assert (
            self._one("metformina", "metformin", age=60, renal_function="normal") == []
        )
        assert (
            self._one("metformina", "metformin", conditions=["insuficiência adrenal"])
            == []
        )

    def test_hepatic_impairment(self):
        (found,) = self._one("metotrexato", "methotrexate", age=50, child_pugh="C")

        assert "hepática" in found["description"]

    def test_unknown_age_creates_no_age_alert(self):
        assert self._one("AAS", "acetylsalicylic acid", age=None) == []


class TestServiceIntegration:
    """Pelo serviço real (identificador + tabelas), sem LLM."""

    @pytest.fixture(scope="class")
    def service(self):
        return get_interaction_service()

    def _types(self, service, drug, **kwargs):
        found = service.analyze_contraindications(
            drug_name=drug,
            patient_conditions=kwargs.pop("conditions", []),
            allergies=kwargs.pop("allergies", []),
            pregnant=kwargs.pop("pregnant", False),
            patient_data=kwargs,
        )
        return {item["type"]: item["severity"] for item in found}

    def test_penicillin_allergy_blocks_amoxicillin(self, service):
        types = self._types(service, "amoxicilina", allergies=["penicilina"])

        assert types == {"Alergia - Mesma Classe Farmacológica": "critical"}

    def test_pregnancy_written_as_condition_blocks_warfarin(self, service):
        types = self._types(service, "varfarina", conditions=["gestante"])

        assert types.get("Contraindicação em Gestação") == "high"

    def test_pregnancy_category_d(self, service):
        types = self._types(service, "lítio", pregnant=True)

        assert types.get("Alto Risco em Gestação") == "high"

    def test_asthma_with_aspirin_uses_canonical_name(self, service):
        """A lista dizia 'aspirin'; o canônico é 'acetylsalicylic acid'."""
        types = self._types(service, "AAS", conditions=["asma"])

        assert any(t.startswith("Contraindicação por asma") for t in types)

    def test_unaccented_condition_matches(self, service):
        types = self._types(service, "ibuprofeno", conditions=["insuficiencia renal"])

        assert any("insuficiencia renal" in t for t in types)

    def test_negative_control(self, service):
        assert self._types(service, "dipirona", age=40) == {}


class TestInteractionBaseFailSafe:
    """Base de interações ausente nunca é 'nenhuma interação'."""

    def test_missing_csv_raises_instead_of_returning_empty(self, tmp_path):
        from backend.app.services.drug_interactions import InteractionBaseUnavailable

        service = get_interaction_service()
        original = service.db_path
        service.db_path = tmp_path / "nao-existe.csv"
        try:
            assert service.interaction_base_available() is False
            with pytest.raises(InteractionBaseUnavailable):
                service.find_interactions("varfarina", ["AAS"])
        finally:
            service.db_path = original

        assert service.interaction_base_available() is True

    @pytest.mark.parametrize(
        "stored,description,expected",
        [
            ("grave", "", "high"),
            ("crítica", "", "critical"),
            ("moderada", "", "medium"),
            ("leve", "", "low"),
            # rótulo desconhecido: nunca abaixo de "medium"
            ("???", "", "medium"),
            (None, "", "medium"),
            # a descrição pode ELEVAR, o rótulo nunca rebaixa
            ("leve", "A may increase the anticoagulant activities of B.", "critical"),
        ],
    )
    def test_database_severity_labels_are_normalized(
        self, stored, description, expected
    ):
        service = get_interaction_service()

        assert service._db_severity(stored, description, "a", "b") == expected


def test_worker_refuses_to_start_in_production_without_interaction_base(tmp_path):
    from types import SimpleNamespace

    from backend.app.workers import analysis_worker

    service = get_interaction_service()
    original = service.db_path
    service.db_path = tmp_path / "ausente.csv"
    try:
        with pytest.raises(SystemExit):
            analysis_worker._ensure_interaction_base(
                SimpleNamespace(is_production=True)
            )
        # fora de produção: apenas avisa
        analysis_worker._ensure_interaction_base(SimpleNamespace(is_production=False))
    finally:
        service.db_path = original
