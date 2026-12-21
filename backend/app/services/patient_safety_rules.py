"""Regras determinísticas de segurança ligadas ao PACIENTE.

Reúne o que antes estava espalhado (ou simplesmente não era aplicado):

- tokenização/limpeza única de nomes de medicamentos;
- alergia por CLASSE farmacológica e reatividade cruzada;
- detecção de gestação citada como condição em texto livre;
- alertas por população (pediatria, idoso, renal, hepático, gestação) a partir
  de ``POPULATION_DRUG_ALERTS``, que existia mas nunca gerava um achado.

Tudo aqui é determinístico e independente do LLM. As listas são um piso de
segurança, não uma base farmacológica completa: o que não for reconhecido
deve levar a revisão humana, nunca a "baixo risco".
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Callable, Dict, Iterable, List, Optional, Set

from .clinical_rules import POPULATION_DRUG_ALERTS, PopulationRisk

# =============================================================================
# Texto
# =============================================================================


def fold(text: Any) -> str:
    """Minúsculas, sem acentos e com espaços normalizados."""
    normalized = unicodedata.normalize("NFKD", str(text or ""))
    stripped = "".join(ch for ch in normalized if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", stripped).strip().lower()


_SEPARATORS = re.compile(r"[,;+\n]")


def split_medications(text: Any) -> List[str]:
    """Divide um campo de medicamentos em itens.

    Um único tokenizador para interações, contraindicações e para o guardrail
    de medicamento não identificado. Antes cada um dividia de um jeito
    (``,`` vs ``,;+\\n``): "varfarina + aspirina" era vista como dois nomes
    válidos pelo guardrail e como um nome desconhecido pela busca de interações.
    """
    return [item.strip() for item in _SEPARATORS.split(str(text or "")) if item.strip()]


_PARENTHESES = re.compile(r"\([^)]*\)|\[[^\]]*\]")
_DOSE = re.compile(
    r"\b\d+(?:[.,]\d+)?\s*"
    r"(?:mcg|µg|ug|mg|g|kg|ml|l|ui|iu|meq|%|gotas?|comprimidos?|capsulas?|cps?|caps?|amp)"
    r"(?:\s*/\s*(?:\d+(?:[.,]\d+)?\s*)?(?:ml|l|kg|dia|dose|h))?\b",
    re.IGNORECASE,
)
_POSOLOGY = re.compile(
    r"\b(?:\d+\s*x\s*(?:/|ao|por)?\s*(?:dia|d|semana)?"
    r"|\d+\s*/\s*\d+\s*h(?:oras?)?"
    r"|de\s+\d+\s+em\s+\d+\s*h(?:oras?)?"
    r"|a\s+cada\s+\d+\s*h(?:oras?)?"
    r"|(?:uma|duas|tres|quatro)\s+vez(?:es)?\s+(?:ao|por)\s+dia"
    r"|ao\s+dia|por\s+dia|se\s+necessario|sn|vo|ev|im|sc)\b",
    re.IGNORECASE,
)
# Sais e ésteres comuns em nomes de bula (o fármaco ativo é o que interessa).
_SALT_PREFIX = re.compile(
    r"^(?:cloridrato|dicloridrato|bromidrato|maleato|besilato|succinato|sulfato"
    r"|fosfato|mesilato|tartarato|hemitartarato|fumarato|hemifumarato|citrato"
    r"|acetato|valerato|propionato|decanoato|oxalato|nitrato|bissulfato)\s+de\s+",
    re.IGNORECASE,
)
_SALT_SUFFIX = re.compile(
    r"\s+(?:sodic[ao]|potassic[ao]|calcic[ao]|magnesian[ao]|dissodic[ao]"
    r"|monoidratad[ao]|di-?hidratad[ao]|tri-?hidratad[ao]|anidr[ao])$",
    re.IGNORECASE,
)


def clean_drug_term(text: Any) -> str:
    """Remove dose, posologia, observações e sal de um nome de medicamento.

    ``"varfarina sódica 5mg 1x/dia"`` -> ``"varfarina"``;
    ``"cloridrato de sertralina"`` -> ``"sertralina"``;
    ``"dipirona (edema de glote)"`` -> ``"dipirona"``.

    Devolve o texto original (aparado) se a limpeza esvaziar o termo.
    """
    original = re.sub(r"\s+", " ", str(text or "")).strip()
    if not original:
        return ""

    working = _PARENTHESES.sub(" ", original)
    folded = fold(working)
    folded = _DOSE.sub(" ", folded)
    folded = _POSOLOGY.sub(" ", folded)
    folded = re.sub(r"\b\d+(?:[.,]\d+)?\b", " ", folded)  # números soltos
    folded = re.sub(r"[^\w\s\-]", " ", folded)
    folded = re.sub(r"\s+", " ", folded).strip()
    folded = _SALT_PREFIX.sub("", folded)
    folded = _SALT_SUFFIX.sub("", folded).strip()

    return folded or original


# =============================================================================
# Alergias: classe farmacológica e reatividade cruzada
# =============================================================================

# class_key -> {label, aliases (como o paciente/clínico escreve a classe),
#               members (nomes PT e canônicos EN, já sem acento)}
ALLERGY_CLASSES: Dict[str, Dict[str, Any]] = {
    "penicillins": {
        "label": "penicilinas",
        "aliases": ["penicilina", "penicilinas", "penicillin", "penicillins"],
        "members": [
            "penicillin",
            "benzylpenicillin",
            "benzilpenicilina",
            "phenoxymethylpenicillin",
            "amoxicillin",
            "amoxicilina",
            "ampicillin",
            "ampicilina",
            "oxacillin",
            "oxacilina",
            "piperacillin",
            "piperacilina",
            "cloxacillin",
            "dicloxacillin",
        ],
    },
    "cephalosporins": {
        "label": "cefalosporinas",
        "aliases": [
            "cefalosporina",
            "cefalosporinas",
            "cephalosporin",
            "cephalosporins",
        ],
        "members": [
            "cephalexin",
            "cefalexin",
            "cefalexina",
            "cefadroxil",
            "cefadroxila",
            "cefazolin",
            "cefazolina",
            "cefuroxime",
            "cefuroxima",
            "cefaclor",
            "ceftriaxone",
            "ceftriaxona",
            "cefotaxime",
            "cefotaxima",
            "ceftazidime",
            "ceftazidima",
            "cefepime",
            "cefepima",
        ],
    },
    "sulfonamides": {
        "label": "sulfonamidas",
        "aliases": ["sulfa", "sulfas", "sulfonamida", "sulfonamidas", "sulfonamide"],
        "members": [
            "sulfamethoxazole",
            "sulfametoxazol",
            "sulfadiazine",
            "sulfadiazina",
            "sulfasalazine",
            "sulfassalazina",
            "cotrimoxazol",
            "co-trimoxazole",
            "bactrim",
        ],
    },
    "nsaids": {
        "label": "anti-inflamatórios não esteroidais (AINEs)",
        "aliases": [
            "aine",
            "aines",
            "nsaid",
            "nsaids",
            "anti-inflamatorio",
            "anti-inflamatorios",
            "antiinflamatorio",
            "antiinflamatorios",
            "anti inflamatorio",
            "salicilato",
            "salicilatos",
        ],
        "members": [
            "acetylsalicylic acid",
            "acido acetilsalicilico",
            "aspirin",
            "aspirina",
            "aas",
            "ibuprofen",
            "ibuprofeno",
            "diclofenac",
            "diclofenaco",
            "naproxen",
            "naproxeno",
            "ketoprofen",
            "cetoprofeno",
            "ketorolac",
            "cetorolaco",
            "nimesulide",
            "nimesulida",
            "piroxicam",
            "meloxicam",
            "indomethacin",
            "indometacina",
            "celecoxib",
            "celecoxibe",
            "etoricoxib",
            "etoricoxibe",
        ],
    },
    "opioids": {
        "label": "opioides",
        "aliases": ["opioide", "opioides", "opiaceo", "opiaceos", "opioid", "opioids"],
        "members": [
            "morphine",
            "morfina",
            "codeine",
            "codeina",
            "tramadol",
            "oxycodone",
            "oxicodona",
            "fentanyl",
            "fentanil",
            "methadone",
            "metadona",
            "meperidine",
            "meperidina",
            "petidina",
        ],
    },
    "quinolones": {
        "label": "quinolonas",
        "aliases": [
            "quinolona",
            "quinolonas",
            "fluoroquinolona",
            "fluoroquinolonas",
            "quinolone",
        ],
        "members": [
            "ciprofloxacin",
            "ciprofloxacino",
            "levofloxacin",
            "levofloxacino",
            "moxifloxacin",
            "moxifloxacino",
            "norfloxacin",
            "norfloxacino",
            "ofloxacin",
            "ofloxacino",
        ],
    },
    "macrolides": {
        "label": "macrolídeos",
        "aliases": ["macrolideo", "macrolideos", "macrolide", "macrolides"],
        "members": [
            "azithromycin",
            "azitromicina",
            "clarithromycin",
            "claritromicina",
            "erythromycin",
            "eritromicina",
        ],
    },
    "ace_inhibitors": {
        "label": "inibidores da ECA",
        "aliases": [
            "ieca",
            "iecas",
            "inibidor da eca",
            "inibidores da eca",
            "ace inhibitor",
        ],
        "members": [
            "captopril",
            "enalapril",
            "lisinopril",
            "ramipril",
            "perindopril",
            "benazepril",
        ],
    },
}

# Reatividade cruzada entre classes distintas (beta-lactâmicos).
CROSS_REACTIVE_CLASSES: Dict[str, Set[str]] = {
    "penicillins": {"cephalosporins"},
    "cephalosporins": {"penicillins"},
}

# Alérgenos que não são medicamentos: não exigem revisão por "não reconhecido".
NON_DRUG_ALLERGENS = {
    "latex",
    "poeira",
    "acaro",
    "acaros",
    "polen",
    "mofo",
    "pelo de gato",
    "pelo de cachorro",
    "picada de inseto",
    "abelha",
    "frutos do mar",
    "camarao",
    "amendoim",
    "leite",
    "lactose",
    "gluten",
    "ovo",
    "soja",
    "nenhuma",
    "nenhum",
    "nega",
    "nega alergias",
    "nao",
    "nkda",
    "sem alergias",
}

_NO_ALLERGY = re.compile(
    r"^(?:nenhum[a]?|nega(?:\s+alergias?)?|nao|sem\s+alergias?|nkda)$"
)


def contains_term(haystack: str, needle: str) -> bool:
    """``needle`` aparece em ``haystack`` como termo inteiro (não substring)."""
    if not haystack or not needle:
        return False
    return (
        re.search(rf"(?<![a-z0-9]){re.escape(needle)}(?![a-z0-9])", haystack)
        is not None
    )


def drug_classes(*names: str) -> Set[str]:
    """Classes de alergia às quais os nomes dados (bruto/canônico) pertencem."""
    folded = [fold(name) for name in names if name]
    found: Set[str] = set()
    for key, spec in ALLERGY_CLASSES.items():
        if any(
            contains_term(name, member) for name in folded for member in spec["members"]
        ):
            found.add(key)
    return found


def allergy_classes(allergy_text: str, canonical: str = "") -> Set[str]:
    """Classes citadas numa alergia: pelo nome da classe ou por um membro dela."""
    folded = fold(allergy_text)
    found = {
        key
        for key, spec in ALLERGY_CLASSES.items()
        if any(contains_term(folded, alias) for alias in spec["aliases"])
    }
    return found | drug_classes(allergy_text, canonical)


def allergy_contraindications(
    drug_name: str,
    drug_canonical: str,
    allergies: Iterable[str],
    normalize: Callable[[str], str],
) -> List[Dict[str, Any]]:
    """Contraindicações por alergia: mesmo fármaco, mesma classe ou classe cruzada.

    A versão anterior comparava apenas substrings dos nomes canônicos: alergia a
    "penicilina" não bloqueava amoxicilina, "AINEs" não bloqueava ibuprofeno e
    "dipirona (edema de glote)" não bloqueava a própria dipirona.

    Args:
        drug_name: Nome informado pelo usuário.
        drug_canonical: Nome canônico já resolvido.
        allergies: Alergias informadas (texto livre).
        normalize: Função de normalização para nome canônico.
    """
    results: List[Dict[str, Any]] = []
    drug_folded = {fold(drug_name), fold(drug_canonical)} - {""}
    classes_of_drug = drug_classes(drug_name, drug_canonical)

    for allergy in allergies or []:
        raw = str(allergy or "").strip()
        if not raw:
            continue
        cleaned = clean_drug_term(raw)
        allergy_canonical = fold(normalize(cleaned) or "")
        allergy_terms = {fold(cleaned), allergy_canonical} - {""}

        same_drug = bool(allergy_terms & drug_folded) or any(
            contains_term(d, a) or contains_term(a, d)
            for a in allergy_terms
            for d in drug_folded
        )
        if same_drug:
            results.append(
                {
                    "type": "Alergia Conhecida",
                    "description": f"Paciente possui alergia conhecida a {raw}",
                    "severity": "critical",
                    "source": "Histórico do Paciente",
                    "recommendation": "CONTRAINDICADO - Não administrar",
                }
            )
            continue

        classes_of_allergy = allergy_classes(cleaned, allergy_canonical)
        shared = classes_of_allergy & classes_of_drug
        if shared:
            label = ALLERGY_CLASSES[sorted(shared)[0]]["label"]
            results.append(
                {
                    "type": "Alergia - Mesma Classe Farmacológica",
                    "description": (
                        f"Paciente possui alergia a {raw}; o medicamento pertence "
                        f"à mesma classe ({label})"
                    ),
                    "severity": "critical",
                    "source": "Histórico do Paciente - Classe farmacológica",
                    "recommendation": (
                        "CONTRAINDICADO - Não administrar sem avaliação de "
                        "alergia por especialista"
                    ),
                }
            )
            continue

        crossed = {
            other
            for cls in classes_of_allergy
            for other in CROSS_REACTIVE_CLASSES.get(cls, set())
        } & classes_of_drug
        if crossed:
            label = ALLERGY_CLASSES[sorted(crossed)[0]]["label"]
            results.append(
                {
                    "type": "Alergia - Possível Reatividade Cruzada",
                    "description": (
                        f"Paciente possui alergia a {raw}; há reatividade cruzada "
                        f"descrita com {label}"
                    ),
                    "severity": "high",
                    "source": "Histórico do Paciente - Reatividade cruzada",
                    "recommendation": (
                        "Avaliar risco-benefício e histórico da reação antes de "
                        "prescrever; considerar alternativa de outra classe"
                    ),
                }
            )

    return results


def unresolved_allergies(
    allergies: Iterable[str], is_identified: Callable[[str], bool]
) -> List[str]:
    """Alergias que não são fármaco, classe nem alérgeno não-medicamentoso conhecido.

    Uma alergia que o sistema não entendeu não pode ser tratada como "sem
    conflito": o chamador deve exigir revisão humana.
    """
    unresolved: List[str] = []
    for allergy in allergies or []:
        raw = str(allergy or "").strip()
        if not raw:
            continue
        cleaned = clean_drug_term(raw)
        folded = fold(cleaned)
        if _NO_ALLERGY.match(folded) or folded in NON_DRUG_ALLERGENS:
            continue
        if any(contains_term(folded, allergen) for allergen in NON_DRUG_ALLERGENS):
            continue
        if allergy_classes(cleaned):
            continue
        try:
            if is_identified(cleaned):
                continue
        except Exception:
            pass
        unresolved.append(raw)
    return unresolved


# =============================================================================
# Gestação citada como condição
# =============================================================================

_PREGNANCY_TERMS = ("gestante", "gestacao", "gravidez", "gravida", "pregnan")
_NEGATION = re.compile(r"\b(?:nao|nega|sem|ex|pos|historico de)\b")


def mentions_pregnancy(conditions: Iterable[str]) -> bool:
    """True se alguma condição em texto livre indica gestação atual.

    Cobre variações sem acento ("gestacao", "gravida") e "gestante", que as
    chaves antigas (``gravidez|gestação|pregnant|grávida``) não reconheciam.
    """
    for condition in conditions or []:
        folded = fold(condition)
        if not any(term in folded for term in _PREGNANCY_TERMS):
            continue
        if _NEGATION.search(folded):
            continue
        return True
    return False


# =============================================================================
# Alertas por população
# =============================================================================

# Nomes das listas de POPULATION_DRUG_ALERTS -> nomes canônicos equivalentes.
_ALERT_NAME_ALIASES: Dict[str, List[str]] = {
    "aspirin": ["acetylsalicylic acid", "aspirin", "aspirina", "aas"],
    "acetaminophen": ["acetaminophen", "paracetamol"],
    "paracetamol": ["acetaminophen", "paracetamol"],
    "nsaid": ALLERGY_CLASSES["nsaids"]["members"],
    "fluoroquinolone": ALLERGY_CLASSES["quinolones"]["members"],
    "statins": [
        "atorvastatin",
        "simvastatin",
        "rosuvastatin",
        "pravastatin",
        "lovastatin",
        "fluvastatin",
        "atorvastatina",
        "sinvastatina",
        "rosuvastatina",
        "pravastatina",
    ],
    "tetracycline": ["tetracycline", "tetraciclina"],
    "doxycycline": ["doxycycline", "doxiciclina"],
    "isotretinoin": ["isotretinoin", "isotretinoina"],
    "thalidomide": ["thalidomide", "talidomida"],
    "valproic acid": ["valproic acid", "valproate", "acido valproico", "valproato"],
    "lithium": ["lithium", "litio"],
}

_POPULATION_LABELS = {
    PopulationRisk.PREGNANCY: "gestantes",
    PopulationRisk.PEDIATRIC: "crianças (< 12 anos)",
    PopulationRisk.GERIATRIC: "idosos (≥ 65 anos, critérios de Beers)",
    PopulationRisk.RENAL_IMPAIRED: "pacientes com função renal reduzida",
    PopulationRisk.HEPATIC_IMPAIRED: "pacientes com disfunção hepática",
}


def alert_matches(alert_name: str, drug_terms: Set[str]) -> bool:
    candidates = [fold(alert_name)] + [
        fold(alias) for alias in _ALERT_NAME_ALIASES.get(alert_name, [])
    ]
    return any(
        contains_term(term, candidate)
        for term in drug_terms
        for candidate in candidates
    )


def _renal_function_reduced(patient_data: Dict[str, Any]) -> Optional[str]:
    """Descrição do motivo se a função renal está reduzida; None caso contrário."""
    gfr = patient_data.get("gfr")
    if isinstance(gfr, (int, float)) and gfr < 60:
        return f"TFG {gfr:g} mL/min"
    stage = str(patient_data.get("renal_stage") or "").upper()
    if stage in {"G3A", "G3B", "G4", "G5"}:
        return f"DRC estágio {stage}"
    legacy = fold(patient_data.get("renal_function"))
    if legacy and legacy not in {"normal", "preservada", "sem alteracao", "ok"}:
        return f"função renal: {patient_data.get('renal_function')}"
    conditions = [fold(c) for c in patient_data.get("conditions") or []]
    for condition in conditions:
        if "insuficiencia renal" in condition or "doenca renal" in condition:
            return "doença renal informada"
        if re.search(r"\b(?:drc|irc|ira|dialise|hemodialise)\b", condition):
            return "doença renal informada"
    return None


def _hepatic_function_reduced(patient_data: Dict[str, Any]) -> Optional[str]:
    child_pugh = str(patient_data.get("child_pugh") or "").upper()
    if child_pugh in {"B", "C"}:
        return f"Child-Pugh {child_pugh}"
    legacy = fold(patient_data.get("hepatic_function"))
    if legacy and legacy not in {"normal", "preservada", "sem alteracao", "ok"}:
        return f"função hepática: {patient_data.get('hepatic_function')}"
    for condition in (fold(c) for c in patient_data.get("conditions") or []):
        if "cirrose" in condition or "insuficiencia hepatica" in condition:
            return "doença hepática informada"
        if "hepatopatia" in condition or "hepatite" in condition:
            return "doença hepática informada"
    return None


def population_contraindications(
    drug_name: str,
    drug_canonical: str,
    patient_data: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """Achados por população a partir de ``POPULATION_DRUG_ALERTS``.

    As tabelas (pediatria, Beers, renal, hepático, gestação categoria D) já
    existiam, mas só eram lidas por funções sem nenhum chamador: uma criança
    de 5 anos com AAS, ou um dialítico com metformina, saía sem contraindicação.

    Lista ``contraindicated`` -> severidade ``high``; ``high_risk`` -> ``medium``.
    """
    patient_data = patient_data or {}
    drug_terms = {fold(drug_name), fold(drug_canonical)} - {""}
    if not drug_terms:
        return []

    populations: List[tuple] = []
    age = patient_data.get("age")
    if isinstance(age, (int, float)) and not isinstance(age, bool):
        if age < 12:
            populations.append((PopulationRisk.PEDIATRIC, f"{int(age)} anos"))
        elif age >= 65:
            populations.append((PopulationRisk.GERIATRIC, f"{int(age)} anos"))
    # Gestação (categorias X e D) é tratada em
    # DrugInteractionService._get_pregnancy_contraindications.
    renal = _renal_function_reduced(patient_data)
    if renal:
        populations.append((PopulationRisk.RENAL_IMPAIRED, renal))
    hepatic = _hepatic_function_reduced(patient_data)
    if hepatic:
        populations.append((PopulationRisk.HEPATIC_IMPAIRED, hepatic))

    results: List[Dict[str, Any]] = []
    for population, detail in populations:
        alerts = POPULATION_DRUG_ALERTS.get(population, {})
        label = _POPULATION_LABELS.get(population, population.value)
        tiers = [("contraindicated", "high"), ("high_risk", "medium")]

        for list_name, severity in tiers:
            if any(
                alert_matches(name, drug_terms) for name in alerts.get(list_name, [])
            ):
                contraindicated = list_name == "contraindicated"
                results.append(
                    {
                        "type": (
                            "Contraindicação por População"
                            if contraindicated
                            else "Uso com Cautela por População"
                        ),
                        "description": (
                            f"Medicamento {'contraindicado' if contraindicated else 'de alto risco'} "
                            f"em {label} ({detail})"
                        ),
                        "severity": severity,
                        "source": "Regras Clínicas - Alertas Populacionais",
                        "recommendation": (
                            "Evitar; discutir alternativa terapêutica com o prescritor"
                            if contraindicated
                            else "Avaliar risco-benefício, ajuste de dose e monitoramento"
                        ),
                    }
                )
                break

    return results
