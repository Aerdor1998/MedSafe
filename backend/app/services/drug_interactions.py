"""
Serviço para análise de interações medicamentosas
Utiliza base de dados CSV com 191k+ interações

SKILLS APLICADAS:
- ULTRATHINK: Integração elegante com agente especializado
- DEBUGGING-STRATEGIES: Root cause fix + logging estruturado
- API-DESIGN-PRINCIPLES: Interface clara e consistente
- CODE-REVIEW-EXCELLENCE: Documentação e rastreabilidade
"""

import csv
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..data import get_drug_synonyms
from ..db.database import get_db_context
from ..db.models import DrugInteraction
from .clinical_rules import (
    DRUG_CLASS_MEMBERS,
    POPULATION_DRUG_ALERTS,
    PopulationRisk,
    get_all_critical_interaction_rules,
)
from .drug_identifier import IdentificationMethod, get_drug_identifier

# Import do agente especializado em classificação
# SKILL: API-DESIGN-PRINCIPLES - Separação correta de responsabilidades
# Movido de agents/ para services/ para evitar circular import
from .interaction_classifier import SeverityLevel, get_classifier_agent
from .openfda_service import OpenFDAService
from .patient_safety_rules import (
    alert_matches,
    allergy_contraindications,
    clean_drug_term,
    contains_term,
    fold,
    mentions_pregnancy,
    population_contraindications,
)

logger = logging.getLogger(__name__)


class InteractionBaseUnavailable(RuntimeError):
    """A base de interações (CSV) não pôde ser lida — resultado seria um falso 'nada'."""


_SEVERITY_RANK = {"low": 0, "medium": 1, "high": 2, "critical": 3}

# Rótulos gravados na tabela drug_interactions (PT/EN) -> vocabulário do sistema.
DB_SEVERITY_ALIASES = {
    "critical": "critical",
    "critica": "critical",
    "critico": "critical",
    "contraindicada": "critical",
    "contraindicado": "critical",
    "high": "high",
    "alta": "high",
    "alto": "high",
    "grave": "high",
    "major": "high",
    "severe": "high",
    "medium": "medium",
    "moderate": "medium",
    "moderada": "medium",
    "moderado": "medium",
    "media": "medium",
    "medio": "medium",
    "low": "low",
    "baixa": "low",
    "baixo": "low",
    "leve": "low",
    "minor": "low",
}


class DrugInteractionService:
    """Serviço para buscar e analisar interações medicamentosas"""

    # Mapa de nomes comerciais/populares → nomes científicos
    # SKILL: ULTRATHINK - Mapeamento abrangente para busca precisa de interações
    DRUG_SYNONYMS = {
        # ===== ESTIMULANTES / TDAH =====
        # Metilfenidato (Ritalina) - CRÍTICO para interações com IMAOs
        "ritalina": "methylphenidate",
        "ritalin": "methylphenidate",
        "metilfenidato": "methylphenidate",
        "concerta": "methylphenidate",
        "methylphenidate": "methylphenidate",
        # Anfetaminas
        "anfetamina": "amphetamine",
        "adderall": "amphetamine",
        "venvanse": "lisdexamfetamine",
        "lisdexanfetamina": "lisdexamfetamine",
        # ===== IMAOs (Inibidores da Monoamina Oxidase) - ALTO RISCO =====
        # Fenelzina
        "fenelzina": "phenelzine",
        "phenelzine": "phenelzine",
        "nardil": "phenelzine",
        # Tranilcipromina
        "tranilcipromina": "tranylcypromine",
        "parnate": "tranylcypromine",
        # Isocarboxazida
        "isocarboxazida": "isocarboxazid",
        "marplan": "isocarboxazid",
        # Selegilina
        "selegilina": "selegiline",
        "emsam": "selegiline",
        "eldepryl": "selegiline",
        # Moclobemida
        "moclobemida": "moclobemide",
        "aurorix": "moclobemide",
        # ===== ANALGÉSICOS =====
        # Aspirina
        "aspirina": "acetylsalicylic acid",
        "aspirin": "acetylsalicylic acid",
        "aas": "acetylsalicylic acid",
        "ácido acetilsalicílico": "acetylsalicylic acid",
        # Paracetamol/Tylenol
        "paracetamol": "acetaminophen",
        "tylenol": "acetaminophen",
        "parac humanoid": "acetaminophen",
        # Tramadol
        "tramadol": "tramadol",
        "tramal": "tramadol",
        # Codeína
        "codeina": "codeine",
        "codeína": "codeine",
        # Dipirona
        "dipirona": "metamizole",
        "novalgina": "metamizole",
        # Ibuprofeno
        "ibuprofeno": "ibuprofen",
        "advil": "ibuprofen",
        "motrin": "ibuprofen",
        # ===== ANTIDEPRESSIVOS =====
        # Sertralina
        "sertralina": "sertraline",
        "zoloft": "sertraline",
        # Fluoxetina
        "fluoxetina": "fluoxetine",
        "prozac": "fluoxetine",
        # Paroxetina
        "paroxetina": "paroxetine",
        "paxil": "paroxetine",
        # Escitalopram
        "escitalopram": "escitalopram",
        "lexapro": "escitalopram",
        # Venlafaxina
        "venlafaxina": "venlafaxine",
        "effexor": "venlafaxine",
        # Duloxetina
        "duloxetina": "duloxetine",
        "cymbalta": "duloxetine",
        # Amitriptilina
        "amitriptilina": "amitriptyline",
        # Nortriptilina
        "nortriptilina": "nortriptyline",
        # Bupropiona
        "bupropiona": "bupropion",
        "wellbutrin": "bupropion",
        # ===== ANTI-HIPERTENSIVOS =====
        # Metformina
        "metformina": "metformin",
        "glifage": "metformin",
        # Losartana
        "losartana": "losartan",
        "losartan potássico": "losartan",
        "cozaar": "losartan",
        # Enalapril
        "enalapril": "enalapril",
        # Captopril
        "captopril": "captopril",
        # Atenolol
        "atenolol": "atenolol",
        # Propranolol
        "propranolol": "propranolol",
        # ===== ESTATINAS =====
        # Atorvastatina
        "atorvastatina": "atorvastatin",
        "lipitor": "atorvastatin",
        # Simvastatina
        "simvastatina": "simvastatin",
        "zocor": "simvastatin",
        # Rosuvastatina
        "rosuvastatina": "rosuvastatin",
        "crestor": "rosuvastatin",
        # ===== ANTICOAGULANTES =====
        # Varfarina
        "varfarina": "warfarin",
        "coumadin": "warfarin",
        "marevan": "warfarin",
        # Rivaroxabana
        "rivaroxabana": "rivaroxaban",
        "xarelto": "rivaroxaban",
        # ===== BENZODIAZEPÍNICOS =====
        # Diazepam
        "diazepam": "diazepam",
        "valium": "diazepam",
        # Clonazepam
        "clonazepam": "clonazepam",
        "rivotril": "clonazepam",
        # Alprazolam
        "alprazolam": "alprazolam",
        "frontal": "alprazolam",
        "xanax": "alprazolam",
        # Lorazepam
        "lorazepam": "lorazepam",
        "lorax": "lorazepam",
        # ===== ANTIBIÓTICOS =====
        # Amoxicilina
        "amoxicilina": "amoxicillin",
        # Azitromicina
        "azitromicina": "azithromycin",
        # Ciprofloxacino
        "ciprofloxacino": "ciprofloxacin",
        # ===== ANTIÁCIDOS / GASTROPROTEÇÃO =====
        # Omeprazol
        "omeprazol": "omeprazole",
        # Pantoprazol
        "pantoprazol": "pantoprazole",
        # Esomeprazol
        "esomeprazol": "esomeprazole",
        # Hidroclorotiazida
        "hidroclorotiazida": "hydrochlorothiazide",
        # ===== ANTIEMÉTICOS =====
        # Ondansetrona
        "ondansetrona": "ondansetron",
        "ondansetron": "ondansetron",
        "vonau": "ondansetron",
        "zofran": "ondansetron",
        # ===== ANTIPSICÓTICOS =====
        # Haloperidol
        "haloperidol": "haloperidol",
        "haldol": "haloperidol",
        # Risperidona
        "risperidona": "risperidone",
        "risperdal": "risperidone",
        # Quetiapina
        "quetiapina": "quetiapine",
        "seroquel": "quetiapine",
        # Olanzapina
        "olanzapina": "olanzapine",
        "zyprexa": "olanzapine",
        # ===== CRÍTICOS ADICIONAIS (PT → EN) =====
        "espironolactona": "spironolactone",
        "spironolactona": "spironolactone",
        "aldactone": "spironolactone",
        "sinvastatina": "simvastatin",
        "omeprazole": "omeprazole",
        "pantoprazole": "pantoprazole",
        "diclofenaco": "diclofenac",
        "voltaren": "diclofenac",
        "cataflam": "diclofenac",
        "metamizol": "metamizole",
        "acetaminofeno": "acetaminophen",
        "insulina": "insulin",
        "insulin": "insulin",
        "glibenclamida": "glyburide",
        "glimepirida": "glimepiride",
        # ===== CARDIOVASCULAR ADICIONAL =====
        "amlodipina": "amlodipine",
        "norvasc": "amlodipine",
        "anlodipino": "amlodipine",
        "carvedilol": "carvedilol",
        "coreg": "carvedilol",
        "metoprolol": "metoprolol",
        "seloken": "metoprolol",
        "bisoprolol": "bisoprolol",
        "concor": "bisoprolol",
        "furosemida": "furosemide",
        "lasix": "furosemide",
        "lisinopril": "lisinopril",
        "ramipril": "ramipril",
        "valsartana": "valsartan",
        "diovan": "valsartan",
        "candesartana": "candesartan",
        "atacand": "candesartan",
        "telmisartana": "telmisartan",
        "micardis": "telmisartan",
        "nifedipina": "nifedipine",
        "adalat": "nifedipine",
        "diltiazem": "diltiazem",
        "verapamil": "verapamil",
        "digoxina": "digoxin",
        "lanoxin": "digoxin",
        # ===== DIABETES ADICIONAL =====
        "glicazida": "gliclazide",
        "diamicron": "gliclazide",
        "sitagliptina": "sitagliptin",
        "januvia": "sitagliptin",
        "janumet": "sitagliptin",
        "vildagliptina": "vildagliptin",
        "galvus": "vildagliptin",
        "linagliptina": "linagliptin",
        "trayenta": "linagliptin",
        "empagliflozina": "empagliflozin",
        "jardiance": "empagliflozin",
        "dapagliflozina": "dapagliflozin",
        "forxiga": "dapagliflozin",
        "canagliflozina": "canagliflozin",
        "invokana": "canagliflozin",
        "liraglutida": "liraglutide",
        "victoza": "liraglutide",
        "saxenda": "liraglutide",
        "dulaglutida": "dulaglutide",
        "trulicity": "dulaglutide",
        "semaglutida": "semaglutide",
        "ozempic": "semaglutide",
        "wegovy": "semaglutide",
        "rybelsus": "semaglutide",
        "pioglitazona": "pioglitazone",
        "actos": "pioglitazone",
        # ===== NEUROLÓGICO/PSIQUIÁTRICO ADICIONAL =====
        "pregabalina": "pregabalin",
        "lyrica": "pregabalin",
        "gabapentina": "gabapentin",
        "neurontin": "gabapentin",
        "carbamazepina": "carbamazepine",
        "tegretol": "carbamazepine",
        "lamotrigina": "lamotrigine",
        "lamictal": "lamotrigine",
        "valproato": "valproic acid",
        "depakene": "valproic acid",
        "depakote": "valproic acid",
        "ácido valproico": "valproic acid",
        "topiramato": "topiramate",
        "topamax": "topiramate",
        "fenitoína": "phenytoin",
        "dilantin": "phenytoin",
        "levetiracetam": "levetiracetam",
        "keppra": "levetiracetam",
        "lítio": "lithium",
        "lithium": "lithium",
        "carbolithium": "lithium",
        "aripiprazol": "aripiprazole",
        "abilify": "aripiprazole",
        "paliperidona": "paliperidone",
        "invega": "paliperidone",
        "zolpidem": "zolpidem",
        "stilnox": "zolpidem",
        "trazodona": "trazodone",
        "donaren": "trazodone",
        "mirtazapina": "mirtazapine",
        "remeron": "mirtazapine",
        "desvenlafaxina": "desvenlafaxine",
        "pristiq": "desvenlafaxine",
        # ===== ANTIBIÓTICOS ADICIONAL =====
        "levofloxacino": "levofloxacin",
        "levaquin": "levofloxacin",
        "moxifloxacino": "moxifloxacin",
        "avelox": "moxifloxacin",
        "claritromicina": "clarithromycin",
        "biaxin": "clarithromycin",
        "metronidazol": "metronidazole",
        "flagyl": "metronidazole",
        "sulfametoxazol": "sulfamethoxazole",
        "bactrim": "sulfamethoxazole",
        "trimetoprima": "trimethoprim",
        "doxiciclina": "doxycycline",
        "clindamicina": "clindamycin",
        "vancomicina": "vancomycin",
        "gentamicina": "gentamicin",
        "cefalexina": "cephalexin",
        "keflex": "cephalexin",
        "ceftriaxona": "ceftriaxone",
        "rocefin": "ceftriaxone",
        "penicilina": "penicillin",
        # ===== ANTICOAGULANTES ADICIONAL =====
        "apixabana": "apixaban",
        "eliquis": "apixaban",
        "dabigatrana": "dabigatran",
        "pradaxa": "dabigatran",
        "edoxabana": "edoxaban",
        "savaysa": "edoxaban",
        "enoxaparina": "enoxaparin",
        "clexane": "enoxaparin",
        "heparina": "heparin",
        "clopidogrel": "clopidogrel",
        "plavix": "clopidogrel",
        "ticagrelor": "ticagrelor",
        "brilinta": "ticagrelor",
        # ===== OTC / COMUM =====
        "naproxeno": "naproxen",
        "flanax": "naproxen",
        "nimesulida": "nimesulide",
        "meloxicam": "meloxicam",
        "mobic": "meloxicam",
        "cetoprofeno": "ketoprofen",
        "piroxicam": "piroxicam",
        "feldene": "piroxicam",
        "prednisona": "prednisone",
        "prednisolona": "prednisolone",
        "dexametasona": "dexamethasone",
        "decadron": "dexamethasone",
        "betametasona": "betamethasone",
        "celestone": "betamethasone",
        "hidrocortisona": "hydrocortisone",
        "cortisol": "hydrocortisone",
        "loratadina": "loratadine",
        "claritin": "loratadine",
        "cetirizina": "cetirizine",
        "zyrtec": "cetirizine",
        "fexofenadina": "fexofenadine",
        "allegra": "fexofenadine",
        "difenidramina": "diphenhydramine",
        "benadryl": "diphenhydramine",
        "ranitidina": "ranitidine",
        "zantac": "ranitidine",
        "famotidina": "famotidine",
        "pepcid": "famotidine",
        # ===== TIREOIDE =====
        "levotiroxina": "levothyroxine",
        "synthroid": "levothyroxine",
        "puran t4": "levothyroxine",
        "euthyrox": "levothyroxine",
        "propiltiouracil": "propylthiouracil",
        "metimazol": "methimazole",
        "tapazole": "methimazole",
        # ===== DISFUNÇÃO ERÉTIL =====
        "sildenafil": "sildenafil",
        "viagra": "sildenafil",
        "tadalafil": "tadalafil",
        "cialis": "tadalafil",
        "vardenafil": "vardenafil",
        "levitra": "vardenafil",
        # ===== HIPERPLASIA PROSTÁTICA =====
        "tansulosina": "tamsulosin",
        "flomax": "tamsulosin",
        "finasterida": "finasteride",
        "proscar": "finasteride",
        "propecia": "finasteride",
        "dutasterida": "dutasteride",
        "avodart": "dutasteride",
        # ===== GOTA =====
        "alopurinol": "allopurinol",
        "zyloprim": "allopurinol",
        "colchicina": "colchicine",
        "febuxostat": "febuxostat",
        "uloric": "febuxostat",
    }

    def __init__(self, llm_client=None):
        self.db_path = (
            Path(__file__).parent.parent.parent.parent
            / "data"
            / "db_drug_interactions.csv"
        )
        self._interactions_cache = None
        # Caches lazy: regras críticas canônicas e mapa reverso de aliases
        self._canonical_rules_cache: Optional[Dict[frozenset, Dict[str, Any]]] = None
        self._alias_reverse_cache: Optional[Dict[str, set]] = None
        self.classifier_agent = get_classifier_agent()  # Agente especializado
        self.openfda_service = OpenFDAService()

        # NOVO: Identificador híbrido (regex + fuzzy + LLM)
        self.drug_identifier = get_drug_identifier(llm_client=llm_client)

        logger.info(f"DrugInteractionService inicializado - Base: {self.db_path}")
        logger.info("🤖 InteractionClassifierAgent integrado")
        logger.info("🔬 HybridDrugIdentifier integrado (regex + fuzzy + LLM)")

    @property
    def interactions_db(self):
        """Lazy loading da base de interações"""
        if self._interactions_cache is None:
            self._load_interactions()
        return self._interactions_cache

    def _load_interactions(self):
        """
        Carregar base de dados de interações - LAZY LOADING ONLY WHEN NEEDED

        IMPORTANTE: Base NÃO é carregada no __init__ para economizar memória
        Interações são buscadas sob demanda via find_interactions()
        """
        try:
            logger.info(
                "📚 Base de interações pronta para busca sob demanda (lazy loading)"
            )
            # Não carregar tudo na memória - apenas indexar o arquivo
            self._interactions_cache = {}  # Cache vazio inicialmente

            if not self.db_path.exists():
                logger.error(f"Arquivo de interações não encontrado: {self.db_path}")
                return

            logger.info(f"Arquivo de interações disponível: {self.db_path}")
            logger.info(
                "   Interações serão buscadas sob demanda para economizar memória"
            )

        except Exception as e:
            logger.error(f"Erro ao verificar base de interações: {e}")
            self._interactions_cache = {}

    def _normalize_drug_name(self, name: str) -> str:
        """
        Normalizar nome do medicamento para busca usando identificador híbrido

        REFATORADO: Agora usa HybridDrugIdentifier que combina:
        1. Exact match no dicionário
        2. Regex patterns para variações
        3. Fuzzy matching para erros de digitação
        4. LLM inference como fallback (se disponível)

        SKILL: ULTRATHINK - Abordagem híbrida elegante
        """
        if not name:
            return ""

        # Usar identificador híbrido
        identification = self.drug_identifier.identify(name)

        # Log do método usado
        if identification.method != IdentificationMethod.NOT_FOUND:
            logger.debug(
                f"   🔄 Identificado '{name}' → '{identification.canonical_name}' "
                f"via {identification.method.value} (confiança: {identification.confidence:.2f})"
            )

        return identification.canonical_name

    def _classify_severity(
        self, description: str, drug1: str = "", drug2: str = ""
    ) -> str:
        """
        Classificar severidade da interação baseado na descrição

        REFATORADO: Agora usa InteractionClassifierAgent (padrão agêntico)
        SKILL: ULTRATHINK - Delegação para agente especializado
        SKILL: DEBUGGING-STRATEGIES - Fix do bug de classificação

        Args:
            description: Descrição da interação
            drug1: Nome do primeiro medicamento (para logging)
            drug2: Nome do segundo medicamento (para logging)

        Returns:
            'critical', 'high', 'medium', 'low'
        """
        # Delegar para agente especializado
        result = self.classifier_agent.classify_interaction(
            description=description, drug1=drug1 or "drug1", drug2=drug2 or "drug2"
        )

        # Validar decisões críticas com Reflection Pattern
        if result.severity == SeverityLevel.CRITICAL:
            result = self.classifier_agent.validate_critical_decision(
                result, description
            )

        # Log detalhado para auditoria
        logger.debug(
            f"   Severidade: {result.severity.value} (confiança: {result.confidence:.2f})"
        )
        logger.debug(f"   Raciocínio: {result.reasoning}")

        return result.severity.value

    def _classify_category(self, description: str) -> str:
        """Classificar categoria da interação"""
        description_lower = description.lower()

        if "cardiotoxic" in description_lower or "cardiac" in description_lower:
            return "Cardiovascular"
        elif "hepatotoxic" in description_lower or "liver" in description_lower:
            return "Hepática"
        elif (
            "nephrotoxic" in description_lower
            or "renal" in description_lower
            or "kidney" in description_lower
        ):
            return "Renal"
        elif (
            "neurotoxic" in description_lower
            or "cns" in description_lower
            or "sedation" in description_lower
        ):
            return "Neurológica"
        elif "photosensitiz" in description_lower:
            return "Fotossensibilidade"
        elif "metabolism" in description_lower or "cyp" in description_lower:
            return "Farmacocinética"
        elif "bleeding" in description_lower or "anticoagulant" in description_lower:
            return "Coagulação"
        else:
            return "Farmacológica"

    def find_interactions(
        self, drug_name: str, other_drugs: List[str]
    ) -> List[Dict[str, Any]]:
        """
        Buscar interações entre um medicamento e uma lista de outros
        OTIMIZADO: Pre-normaliza medicamentos e usa filtro rápido antes de normalização completa

        Args:
            drug_name: Nome do medicamento principal
            other_drugs: Lista de outros medicamentos em uso

        Returns:
            Lista de interações encontradas (apenas as relevantes)
        """
        interactions = []

        # Pre-normalize all input drugs ONCE (not per row!)
        drug_normalized = self._normalize_drug_name(drug_name)
        other_normalized_map = {}
        for other in other_drugs:
            if other and other.strip():
                other_normalized_map[other] = self._normalize_drug_name(other)

        # Build search variants for the fast filter: raw + canônico + aliases.
        # ROOT CAUSE FIX: o filtro rápido compara contra o texto CRU do CSV;
        # usar só o nome canônico ("acetylsalicylic acid") pulava linhas
        # escritas com sinônimos ("Aspirin") antes da checagem detalhada.
        search_drugs: set = set()
        for raw, norm in [(drug_name, drug_normalized)] + list(
            other_normalized_map.items()
        ):
            search_drugs |= self._get_search_variants(raw, norm)
        search_drugs.discard("")

        # LGPD/PHI: avoid logging medication names in plaintext
        logger.info(
            "Buscando interações (other_meds_count=%s)", len(other_normalized_map)
        )

        if not other_normalized_map:
            logger.info("   No other medications to check for interactions")
            return []

        # 0) DB lookup (se a tabela drug_interactions estiver populada).
        # NÃO encerra a busca: antes, um acerto no banco para o par A–B devolvia
        # só ele e escondia as interações do CSV para os pares A–C, A–D...
        db_results: List[Dict[str, Any]] = []
        try:
            db_results = self._find_interactions_db(
                drug_normalized, other_normalized_map
            )
            if db_results:
                logger.info(f"DB interactions found: {len(db_results)}")
        except Exception as e:
            logger.debug(f"DB lookup skipped/fallback to CSV: {e}")
        db_pairs = {frozenset((i.get("drug1"), i.get("drug2"))) for i in db_results}

        # 1) Fallback: Buscar interações no CSV com filtro rápido
        try:
            with open(self.db_path, "r", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                rows_scanned = 0
                rows_checked = 0

                for row in reader:
                    rows_scanned += 1

                    # FAST FILTER: Skip rows that can't possibly match
                    # Check if raw drug names (lowercase) contain any of our search terms
                    drug1_raw = row["Drug 1"].lower()
                    drug2_raw = row["Drug 2"].lower()

                    # Quick check: does this row potentially involve our drugs?
                    might_match = False
                    for search_term in search_drugs:
                        if search_term in drug1_raw or search_term in drug2_raw:
                            might_match = True
                            break

                    if not might_match:
                        continue  # Skip this row - no potential match

                    # DETAILED CHECK: Only normalize when there's potential match
                    rows_checked += 1
                    drug1_normalized = self._normalize_drug_name(row["Drug 1"])
                    drug2_normalized = self._normalize_drug_name(row["Drug 2"])

                    # Check if interaction involves our drugs
                    for other_drug, other_norm in other_normalized_map.items():
                        # Match bidirecional
                        if (
                            drug_normalized == drug1_normalized
                            and other_norm == drug2_normalized
                        ) or (
                            drug_normalized == drug2_normalized
                            and other_norm == drug1_normalized
                        ):
                            # Par já devolvido pelo banco: não duplicar
                            if frozenset((drug_normalized, other_norm)) in db_pairs:
                                break
                            interaction_data = {
                                "drug1": row["Drug 1"],
                                "drug2": row["Drug 2"],
                                "description": row["Interaction Description"],
                                "severity": self._classify_severity(
                                    row["Interaction Description"],
                                    row["Drug 1"],
                                    row["Drug 2"],
                                ),
                                "category": self._classify_category(
                                    row["Interaction Description"]
                                ),
                            }

                            interactions.append(interaction_data)
                            logger.info(
                                f"   Interação encontrada: {drug_name} + {other_drug} ({interaction_data['severity']})"
                            )
                            break  # Found interaction, next row

                logger.info(
                    f"Total de interações encontradas: {len(interactions)} "
                    f"(escaneadas {rows_scanned}, verificadas {rows_checked})"
                )

        except Exception as e:
            # FAIL-SAFE: base ilegível/ausente NÃO é "nenhuma interação". Antes o
            # erro era só logado e a função devolvia [] — com o CSV fora do
            # container, toda análise saía sem interações e "saudável".
            logger.error("Base de interações indisponível: %s", type(e).__name__)
            raise InteractionBaseUnavailable(
                "Base de interações medicamentosas indisponível"
            ) from e

        return db_results + interactions

    def interaction_base_available(self) -> bool:
        """True se o arquivo da base de interações existe e não está vazio."""
        try:
            return self.db_path.is_file() and self.db_path.stat().st_size > 0
        except OSError:
            return False

    def _find_interactions_db(
        self, drug_norm: str, other_map: Dict[str, str]
    ) -> List[Dict[str, Any]]:
        """
        Lookup interactions by canonical pairs in Postgres.

        Stores pairs in sorted (a_norm, b_norm) order for indexed lookup.
        """
        if not drug_norm or not other_map:
            return []

        interactions: List[Dict[str, Any]] = []

        with get_db_context() as db:
            for other_raw, other_norm in other_map.items():
                if not other_norm:
                    continue

                a_norm, b_norm = sorted([drug_norm, other_norm])
                row = (
                    db.query(DrugInteraction)
                    .filter(DrugInteraction.drug_a_norm == a_norm)
                    .filter(DrugInteraction.drug_b_norm == b_norm)
                    .first()
                )
                if not row:
                    continue

                desc = row.clinical_effect or row.mechanism or ""
                interactions.append(
                    {
                        "drug1": drug_norm,
                        "drug2": other_norm,
                        "description": desc,
                        "severity": self._db_severity(
                            row.severity, desc, drug_norm, other_norm
                        ),
                        "category": row.interaction_type or "DrugInteractionDB",
                        "source": row.source or "db",
                    }
                )

        return interactions

    def _db_severity(
        self, stored: Optional[str], description: str, drug_a: str, drug_b: str
    ) -> str:
        """Severidade de uma linha do banco no vocabulário do sistema.

        Os scripts de carga gravam rótulos em português ("grave", "crítica",
        "moderada"...). Todo o resto do sistema compara com
        critical/high/medium/low: um "grave" valia ZERO na ordenação e o risco
        geral saía "low". Rótulo desconhecido nunca rebaixa: usa o maior entre o
        mapeado e o classificado pela descrição.
        """
        mapped = DB_SEVERITY_ALIASES.get(fold(stored)) if stored else None
        if mapped is None:
            # Sem rótulo reconhecível: descrição decide, com piso "medium".
            mapped = "medium"
        if not (description or "").strip():
            return mapped  # nada para classificar: vale o rótulo gravado
        classified = self._classify_severity(description, drug_a, drug_b)
        return max((mapped, classified), key=lambda level: _SEVERITY_RANK.get(level, 1))

    async def find_interactions_with_fallback(
        self, drug_name: str, other_drugs: List[str]
    ) -> List[Dict[str, Any]]:
        """
        Busca interações com fallback para OpenFDA e regras clínicas conhecidas
        """
        interactions = self.find_interactions(drug_name, other_drugs)

        if interactions:
            return interactions

        logger.info("CSV não encontrou interações, tentando OpenFDA...")

        try:
            openfda_interactions = await self._query_openfda(drug_name, other_drugs)
            if openfda_interactions:
                logger.info(f"OpenFDA encontrou {len(openfda_interactions)} interações")
                return openfda_interactions
        except Exception as e:
            logger.warning(f"OpenFDA fallback falhou: {e}")

        return self._check_known_clinical_rules(drug_name, other_drugs)

    async def _query_openfda(
        self, drug_name: str, other_drugs: List[str]
    ) -> List[Dict[str, Any]]:
        """
        Consulta OpenFDA para validar interações com base em bulas/labels.
        """
        if not self.openfda_service:
            return []

        interactions: List[Dict[str, Any]] = []
        primary_norm = self._normalize_drug_name(drug_name)

        # Buscar bula (label) e eventos adversos
        label = await self.openfda_service.get_drug_label(primary_norm)

        # Consolidar texto relevante
        label_sections = []
        if label:
            for key in [
                "drug_interactions",
                "drug_interactions_table",
                "warnings",
                "warnings_and_cautions",
            ]:
                value = label.get(key)
                if isinstance(value, list):
                    label_sections.extend(value)
                elif isinstance(value, str):
                    label_sections.append(value)

        label_text = " ".join(label_sections).lower() if label_sections else ""

        for other in other_drugs:
            if not other or not other.strip():
                continue
            other_norm = self._normalize_drug_name(other)
            if not other_norm:
                continue

            if other_norm in label_text:
                severity = "high" if "contraindicat" in label_text else "medium"
                interactions.append(
                    {
                        "drug1": drug_name,
                        "drug2": other,
                        "description": "OpenFDA label mentions interaction",
                        "severity": severity,
                        "category": "OpenFDA",
                        "source": "openfda_label",
                    }
                )

        return interactions

    async def find_interactions_openfda(
        self, drug_name: str, other_drugs: List[str]
    ) -> List[Dict[str, Any]]:
        """Consulta OpenFDA independentemente do CSV para validação."""
        try:
            return await self._query_openfda(drug_name, other_drugs)
        except Exception as e:
            logger.warning(f"OpenFDA validation failed: {e}")
            return []

    def _expand_rule_drug(self, name: str) -> set:
        """
        Expandir um lado de uma regra para nomes canônicos.

        Classes farmacológicas (ex: 'nsaid') expandem para todos os membros;
        nomes simples passam pelo MESMO normalizador usado nos medicamentos
        do paciente — invariante que garante o matching canônico.
        """
        token = (name or "").lower().strip()
        if not token:
            return set()
        if token in DRUG_CLASS_MEMBERS:
            return {
                (self._normalize_drug_name(m) or m.lower().strip())
                for m in DRUG_CLASS_MEMBERS[token]
            }
        return {self._normalize_drug_name(token) or token}

    def _get_canonical_critical_rules(self) -> Dict[frozenset, Dict[str, Any]]:
        """
        Regras críticas com chaves canônicas (cache lazy).

        ROOT CAUSE FIX: as chaves cruas ('aspirin') nunca casavam com a
        saída do normalizador ('acetylsalicylic acid'), então NENHUMA regra
        crítica disparava. Agora ambos os lados passam pelo mesmo
        normalizador e classes (nsaid) são expandidas. Em colisão de pares,
        prevalece a maior severidade.
        """
        if self._canonical_rules_cache is not None:
            return self._canonical_rules_cache

        severity_order = {"critical": 4, "high": 3, "medium": 2, "low": 1}
        canonical: Dict[frozenset, Dict[str, Any]] = {}

        for rule in get_all_critical_interaction_rules():
            drug_a, drug_b = rule["drugs"]
            for ca in self._expand_rule_drug(drug_a):
                for cb in self._expand_rule_drug(drug_b):
                    if not ca or not cb or ca == cb:
                        continue
                    key = frozenset((ca, cb))
                    existing = canonical.get(key)
                    if existing is None or severity_order.get(
                        rule.get("severity", ""), 0
                    ) > severity_order.get(existing.get("severity", ""), 0):
                        canonical[key] = rule

        self._canonical_rules_cache = canonical
        logger.info(f"Regras clínicas canônicas carregadas: {len(canonical)} pares")
        return canonical

    def _get_alias_reverse_map(self) -> Dict[str, set]:
        """
        Mapa nome -> grupo de aliases equivalentes (service + YAML), lazy.
        Usado pelo filtro rápido do CSV para não perder linhas com sinônimos.
        """
        if self._alias_reverse_cache is not None:
            return self._alias_reverse_cache

        reverse: Dict[str, set] = {}

        def _add_group(group: set) -> None:
            for member in group:
                reverse.setdefault(member, set()).update(group)

        for synonym, canonical in self.DRUG_SYNONYMS.items():
            _add_group({synonym.lower().strip(), canonical.lower().strip()})

        try:
            for canonical, syns in (get_drug_synonyms() or {}).items():
                group = {canonical.lower().strip()} | {
                    str(s).lower().strip() for s in (syns or [])
                }
                _add_group(group)
        except Exception:
            logger.debug("Sinônimos YAML indisponíveis para o filtro rápido")

        self._alias_reverse_cache = reverse
        return reverse

    def _get_search_variants(self, raw: str, canonical: str) -> set:
        """Variantes de busca (cru + canônico + aliases) para o fast filter."""
        variants: set = set()
        aliases = self._get_alias_reverse_map()
        if raw and raw.strip():
            raw_lower = raw.lower().strip()
            variants.add(raw_lower)
            variants |= aliases.get(raw_lower, set())
        if canonical:
            canon = canonical.lower().strip()
            variants.add(canon)
            variants |= aliases.get(canon, set())
        return variants

    def _check_known_clinical_rules(
        self, drug_name: str, other_drugs: List[str]
    ) -> List[Dict[str, Any]]:
        """
        Camada determinística: regras clínicas críticas conhecidas.

        Matching canônico bilateral — 'aspirina'+'varfarina', 'AAS'+'Marevan'
        e 'aspirin'+'warfarin' casam com a mesma regra. Esta camada SEMPRE
        deve ser consultada pelo pipeline (não apenas como fallback).
        """
        results: List[Dict[str, Any]] = []
        primary = self._normalize_drug_name(drug_name) or (
            (drug_name or "").lower().strip()
        )
        if not primary:
            return results

        rules = self._get_canonical_critical_rules()

        for other in other_drugs:
            if not other or not other.strip():
                continue
            other_norm = self._normalize_drug_name(other) or other.lower().strip()
            pair = frozenset((primary, other_norm))
            if len(pair) < 2:
                continue
            data = rules.get(pair)
            if data:
                results.append(
                    {
                        "drug1": drug_name,
                        "drug2": other,
                        "description": data.get(
                            "effect", "Interação clínica conhecida"
                        ),
                        "severity": data.get("severity", "high"),
                        "category": data.get("category", "ClinicalRule"),
                        "mechanism": data.get("mechanism"),
                        "recommendation": data.get("recommendation"),
                    }
                )

        if results:
            logger.info(f"Regras clínicas retornaram {len(results)} interações")

        return results

    def analyze_contraindications(
        self,
        drug_name: str,
        patient_conditions: List[str],
        allergies: List[str],
        pregnant: bool = False,
        patient_data: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Analisar contraindicações baseado em condições do paciente

        Args:
            drug_name: Nome do medicamento
            patient_conditions: Condições médicas do paciente
            allergies: Alergias conhecidas
            pregnant: Se o paciente está grávida (campo booleano do paciente)
            patient_data: Dados completos do paciente (idade, função renal/
                hepática...) para os alertas por população

        Returns:
            Lista de contraindicações identificadas
        """
        contraindications = []
        drug_clean = clean_drug_term(drug_name)
        drug_normalized = self._normalize_drug_name(drug_clean)

        # Gestação: campo booleano OU citada nas condições em texto livre
        # ("gestante", "gestacao", "gravida"...).
        pregnant = bool(pregnant) or mentions_pregnancy(patient_conditions)
        if pregnant:
            contraindications.extend(
                self._get_pregnancy_contraindications(drug_normalized)
            )

        # Alergias: mesmo fármaco, mesma classe e reatividade cruzada
        contraindications.extend(
            allergy_contraindications(
                drug_name=drug_clean,
                drug_canonical=drug_normalized,
                allergies=allergies,
                normalize=self._normalize_drug_name,
            )
        )

        # Alertas por população (pediatria, idoso, renal, hepático, gestação D)
        contraindications.extend(
            population_contraindications(
                drug_name=drug_clean,
                drug_canonical=drug_normalized,
                patient_data=patient_data or {},
            )
        )

        # Contraindicações baseadas em condições comuns
        condition_contraindications = self._get_condition_contraindications(
            drug_normalized, patient_conditions
        )
        contraindications.extend(condition_contraindications)

        return contraindications

    def _get_pregnancy_contraindications(
        self, drug_normalized: str
    ) -> List[Dict[str, Any]]:
        """
        Contraindicações para gestantes (teratogênicos categoria X FDA).

        Usa o nome canônico (já resolvido pelo HybridDrugIdentifier, PT→EN)
        para casar com POPULATION_DRUG_ALERTS[PREGNANCY]["contraindicated"].
        """
        if not drug_normalized:
            return []

        drug_lower = drug_normalized.lower()
        contraindicated_list = POPULATION_DRUG_ALERTS.get(
            PopulationRisk.PREGNANCY, {}
        ).get("contraindicated", [])

        for contraindicated in contraindicated_list:
            if alert_matches(contraindicated, {fold(drug_lower)}):
                # LGPD/PHI: não logar nome do medicamento em plaintext
                logger.info(
                    "Contraindicação de gravidez detectada (teratogênico categoria X)"
                )
                return [
                    {
                        "type": "Contraindicação em Gestação",
                        "description": (
                            "Medicamento teratogênico (categoria X FDA) "
                            "contraindicado durante a gravidez"
                        ),
                        "severity": "high",
                        "source": "Regras Clínicas - Alertas Populacionais (FDA)",
                        "recommendation": (
                            "CONTRAINDICADO em gestantes - discutir alternativa "
                            "terapêutica com o prescritor"
                        ),
                    }
                ]

        high_risk_list = POPULATION_DRUG_ALERTS.get(PopulationRisk.PREGNANCY, {}).get(
            "high_risk", []
        )
        if any(alert_matches(name, {fold(drug_lower)}) for name in high_risk_list):
            logger.info("Medicamento de alto risco na gestação detectado (categoria D)")
            return [
                {
                    "type": "Alto Risco em Gestação",
                    "description": (
                        "Medicamento com risco fetal demonstrado (categoria D FDA): "
                        "uso na gravidez apenas se o benefício superar o risco"
                    ),
                    "severity": "high",
                    "source": "Regras Clínicas - Alertas Populacionais (FDA)",
                    "recommendation": (
                        "Evitar na gestação; discutir alternativa terapêutica "
                        "com o prescritor"
                    ),
                }
            ]

        return []

    def _get_condition_contraindications(
        self, drug_normalized: str, conditions: List[str]
    ) -> List[Dict[str, Any]]:
        """Contraindicações baseadas em condições médicas"""
        contraindications = []

        # Mapa de condições -> medicamentos contraindicados (expandido PT/EN)
        condition_drug_map = {
            # Gravidez
            "gravidez": [
                "methotrexate",
                "isotretinoin",
                "warfarin",
                "valproic acid",
                "atorvastatin",
                "simvastatin",
                "rosuvastatin",
            ],
            "gestação": [
                "methotrexate",
                "isotretinoin",
                "warfarin",
                "valproic acid",
                "atorvastatin",
                "simvastatin",
                "rosuvastatin",
            ],
            "pregnant": [
                "methotrexate",
                "isotretinoin",
                "warfarin",
                "valproic acid",
                "atorvastatin",
                "simvastatin",
                "rosuvastatin",
            ],
            "grávida": [
                "methotrexate",
                "isotretinoin",
                "warfarin",
                "valproic acid",
                "atorvastatin",
                "simvastatin",
                "rosuvastatin",
            ],
            # Insuficiência Renal
            "insuficiência renal": [
                "metformin",
                "nsaid",
                "ibuprofen",
                "diclofenac",
                "naproxen",
                "lithium",
                "spironolactone",
                "enalapril",
                "lisinopril",
            ],
            "renal": [
                "metformin",
                "nsaid",
                "ibuprofen",
                "diclofenac",
                "naproxen",
                "lithium",
                "spironolactone",
                "enalapril",
                "lisinopril",
            ],
            "kidney": [
                "metformin",
                "nsaid",
                "ibuprofen",
                "diclofenac",
                "naproxen",
                "lithium",
                "spironolactone",
                "enalapril",
                "lisinopril",
            ],
            "doença renal": [
                "metformin",
                "nsaid",
                "ibuprofen",
                "diclofenac",
                "naproxen",
                "lithium",
                "spironolactone",
            ],
            # Insuficiência Hepática
            "insuficiência hepática": [
                "acetaminophen",
                "paracetamol",
                "simvastatin",
                "atorvastatin",
                "methotrexate",
            ],
            "liver": [
                "acetaminophen",
                "paracetamol",
                "simvastatin",
                "atorvastatin",
                "methotrexate",
            ],
            "hepática": [
                "acetaminophen",
                "paracetamol",
                "simvastatin",
                "atorvastatin",
                "methotrexate",
            ],
            "cirrose": [
                "acetaminophen",
                "paracetamol",
                "simvastatin",
                "atorvastatin",
                "methotrexate",
            ],
            # Cardiovascular
            "insuficiência cardíaca": [
                "nsaid",
                "ibuprofen",
                "diclofenac",
                "verapamil",
                "diltiazem",
            ],
            "heart failure": [
                "nsaid",
                "ibuprofen",
                "diclofenac",
                "verapamil",
                "diltiazem",
            ],
            "cardíaca": ["nsaid", "ibuprofen", "diclofenac"],
            # Hipercalemia / Potássio alto
            "hipercalemia": [
                "spironolactone",
                "enalapril",
                "losartan",
                "lisinopril",
                "potassium",
            ],
            "hyperkalemia": [
                "spironolactone",
                "enalapril",
                "losartan",
                "lisinopril",
                "potassium",
            ],
            "potássio alto": ["spironolactone", "enalapril", "losartan", "lisinopril"],
            # Diabetes
            "diabetes": ["corticosteroid", "prednisone", "dexamethasone"],
            "diabético": ["corticosteroid", "prednisone", "dexamethasone"],
            # Asma
            "asma": ["propranolol", "atenolol", "metoprolol", "aspirin"],
            "asthma": ["propranolol", "atenolol", "metoprolol", "aspirin"],
            # Úlcera gástrica
            "úlcera": ["nsaid", "ibuprofen", "aspirin", "diclofenac", "naproxen"],
            "ulcer": ["nsaid", "ibuprofen", "aspirin", "diclofenac", "naproxen"],
            "gástrica": ["nsaid", "ibuprofen", "aspirin", "diclofenac"],
            # Hipertensão
            "hipertensão": [],  # Não é contraindicação, mas pode exigir ajustes
            "hypertension": [],
        }

        # Comparação sem acento e por termo inteiro: "insuficiencia cardiaca"
        # (sem acento) não casava com a chave acentuada, "renal" casava dentro
        # de "adrenal", e listas com "aspirin"/"nsaid" nunca casavam com o nome
        # canônico ("acetylsalicylic acid") nem com os AINEs não listados.
        drug_terms = {fold(drug_normalized)} - {""}
        seen_pairs = set()
        for condition in conditions:
            condition_folded = fold(condition)
            for condition_key, contraindicated_drugs in condition_drug_map.items():
                if contains_term(condition_folded, fold(condition_key)):
                    for contra_drug in contraindicated_drugs:
                        if (condition, contra_drug) in seen_pairs:
                            continue
                        if alert_matches(contra_drug, drug_terms):
                            seen_pairs.add((condition, contra_drug))
                            contraindications.append(
                                {
                                    "type": f"Contraindicação por {condition}",
                                    "description": (
                                        f"{contra_drug.capitalize()} pode ser "
                                        f"contraindicado em pacientes com {condition}"
                                    ),
                                    "severity": "high",
                                    "source": "Diretrizes Clínicas",
                                    "recommendation": "Avaliar alternativas terapêuticas com médico",
                                }
                            )

        return contraindications

    def calculate_overall_risk(
        self,
        interactions: List[Dict[str, Any]],
        contraindications: List[Dict[str, Any]],
    ) -> str:
        """
        Calcular nível de risco geral baseado em interações e contraindicações

        SKILL: ULTRATHINK - Lógica clara e auditável
        SKILL: DEBUGGING-STRATEGIES - Logging detalhado para rastreabilidade

        Algoritmo:
        1. CRITICAL: Se há pelo menos 1 interação/contraindicação crítica
        2. HIGH: Se há pelo menos 1 high (mas nenhuma critical)
        3. MEDIUM: Se há pelo menos 1 medium (mas nenhuma high/critical)
        4. LOW: Caso contrário

        Returns:
            'critical', 'high', 'medium', 'low'
        """
        logger.info("Calculando risco geral...")
        logger.info(
            f"   {len(interactions)} interações, {len(contraindications)} contraindicações"
        )

        # Contar severidades
        critical_contraindications = [
            c for c in contraindications if c.get("severity") == "critical"
        ]
        critical_interactions = [
            i for i in interactions if i.get("severity") == "critical"
        ]

        high_contraindications = [
            c for c in contraindications if c.get("severity") == "high"
        ]
        high_interactions = [i for i in interactions if i.get("severity") == "high"]

        medium_contraindications = [
            c for c in contraindications if c.get("severity") == "medium"
        ]
        medium_interactions = [i for i in interactions if i.get("severity") == "medium"]

        # 1. Se há contraindicações ou interações CRÍTICAS → CRITICAL
        if critical_contraindications or critical_interactions:
            logger.warning("🔴 RISCO CRÍTICO identificado:")
            if critical_contraindications:
                logger.warning(
                    f"   - {len(critical_contraindications)} contraindicação(ões) crítica(s)"
                )
            if critical_interactions:
                logger.warning(
                    f"   - {len(critical_interactions)} interação(ões) crítica(s)"
                )
            return "critical"

        # 2. Se há pelo menos 1 HIGH → HIGH
        high_count = len(high_contraindications) + len(high_interactions)
        if high_count >= 1:
            logger.warning("🟠 RISCO ALTO identificado:")
            if high_contraindications:
                logger.warning(
                    f"   - {len(high_contraindications)} contraindicação(ões) de alto risco"
                )
            if high_interactions:
                logger.warning(
                    f"   - {len(high_interactions)} interação(ões) de alto risco"
                )
            return "high"

        # 3. Se há pelo menos 1 MEDIUM → MEDIUM
        medium_count = len(medium_contraindications) + len(medium_interactions)
        if medium_count >= 1:
            logger.info("🟡 RISCO MODERADO identificado:")
            if medium_contraindications:
                logger.info(
                    f"   - {len(medium_contraindications)} contraindicação(ões) moderada(s)"
                )
            if medium_interactions:
                logger.info(
                    f"   - {len(medium_interactions)} interação(ões) moderada(s)"
                )
            return "medium"

        # 4. Sem interações significativas → LOW
        logger.info("🟢 RISCO BAIXO - Sem interações significativas identificadas")
        return "low"


# Instância global (singleton)
_interaction_service = None


def normalize_drug_name(drug_name: str) -> str:
    """
    Normalize drug name for consistent matching

    Args:
        drug_name: Drug name to normalize

    Returns:
        Normalized drug name (lowercase, trimmed)
    """
    if not drug_name:
        return ""

    # Convert to lowercase and remove extra whitespace
    normalized = drug_name.lower().strip()

    # Remove common suffixes/prefixes
    normalized = normalized.replace(" hcl", "").replace(" sulfate", "")
    normalized = normalized.replace(" sodium", "").replace(" potassium", "")

    return normalized


def get_interaction_service() -> DrugInteractionService:
    """Obter instância do serviço de interações.

    O identificador híbrido recebe um LLM local como fallback (etapa 4)
    para nomes comerciais fora dos dicionários/base ANVISA — antes o
    fallback existia mas nunca era ligado em produção.
    """
    global _interaction_service
    if _interaction_service is None:
        llm_client = None
        try:
            from langchain_ollama import ChatOllama

            from ..langgraph_agents.config import get_settings

            s = get_settings()
            llm_client = ChatOllama(
                base_url=s.ollama_base_url,
                model=s.ollama_local_model,
                temperature=0.0,
                num_predict=30,
                client_kwargs={
                    "timeout": min(30, getattr(s, "ollama_timeout", 30) or 30)
                },
            )
            logger.info(
                f"🔮 LLM fallback do identificador habilitado ({s.ollama_local_model})"
            )
        except Exception as e:
            logger.warning(f"LLM fallback do identificador indisponível: {e}")
        _interaction_service = DrugInteractionService(llm_client=llm_client)
    return _interaction_service
