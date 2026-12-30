import html as html_lib
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Set, Tuple

from .ats_clients import RawJob
from .config import (
    COMPILED_TECH_PATTERNS,
    DEPARTMENT_RULES,
    INTENT_MIGRATION_RE,
    SENIORITY_RULES,
    WORK_MODE_HYBRID_RE,
    WORK_MODE_ONSITE_RE,
    WORK_MODE_REMOTE_RE,
)

# Швидке очищення HTML без побудови важкого DOM-дерева
SCRIPT_STYLE_RE = re.compile(
    r"<(?:script|style|noscript)[^>]*>.*?</(?:script|style|noscript)>",
    re.IGNORECASE | re.DOTALL,
)
HTML_TAG_RE = re.compile(r"<[^>]+>")
WHITESPACE_RE = re.compile(r"\s+")
MAX_JD_CHARS_FOR_ANALYSIS: int = 12000

# Розширений regex для парсингу зарплатних вилок (включно з US$/CA$, пробілами/крапками, K-форматом, OTE)
SALARY_RANGE_RE = re.compile(
    r"(?P<cur>US\$|CA\$|AU\$|\$|€|£|\bUSD\b|\bEUR\b|\bGBP\b|\bCAD\b|\bAUD\b)\s*"
    r"(?P<min>\d{2,3}(?:[,.\s]\d{3})+|\d{2,3}(?:\.\d+)?\s?[kK])\s*"
    r"(?:to|-|–|—|~)\s*"
    r"(?:(?:US\$|CA\$|AU\$|\$|€|£|\bUSD\b|\bEUR\b|\bGBP\b|\bCAD\b|\bAUD\b)\s*)?"
    r"(?P<max>\d{2,3}(?:[,.\s]\d{3})+|\d{2,3}(?:\.\d+)?\s?[kK])"
    r"(?:\s*(?:/|per\s+)?(?P<period>year|yr|annum|annual|annually|month|mo|hour|hr))?",
    re.IGNORECASE,
)

# Формат із валютою після суми (напр. "200,000 - 250,000 USD")
SALARY_RANGE_POST_CUR_RE = re.compile(
    r"(?P<min>\d{2,3}(?:[,.\s]\d{3})+|\d{2,3}(?:\.\d+)?\s?[kK])\s*"
    r"(?:to|-|–|—|~)\s*"
    r"(?P<max>\d{2,3}(?:[,.\s]\d{3})+|\d{2,3}(?:\.\d+)?\s?[kK])\s*"
    r"(?P<cur>\bUSD\b|\bEUR\b|\bGBP\b|\bCAD\b|\bAUD\b|\$|€|£)"
    r"(?:\s*(?:/|per\s+)?(?P<period>year|yr|annum|annual|annually|month|mo|hour|hr))?",
    re.IGNORECASE,
)

SALARY_TYPE_OTE_RE = re.compile(r"\b(?:ote|on[- ]target\s+earnings?)\b", re.IGNORECASE)
SALARY_TYPE_TOTAL_RE = re.compile(r"\b(?:total\s+comp(?:ensation)?|total\s+cash|tc)\b", re.IGNORECASE)
SALARY_TYPE_BASE_RE = re.compile(r"\b(?:base\s+salary|base\s+pay|base\s+compensation|annual\s+base)\b", re.IGNORECASE)

CURRENCY_SYMBOL_MAP: Dict[str, str] = {
    "$": "USD",
    "US$": "USD",
    "CA$": "CAD",
    "AU$": "AUD",
    "€": "EUR",
    "£": "GBP",
    "USD": "USD",
    "EUR": "EUR",
    "GBP": "GBP",
    "CAD": "CAD",
    "AUD": "AUD",
}

# Патерни клієнтського / маркетингового шуму ("trusted by OpenAI, Ramp...", "customers like Figma...")
CUSTOMER_NOISE_BEFORE_RE = re.compile(
    r"(?:trusted\s+by|loved\s+by|used\s+by|chosen\s+by|adopted\s+by|backed\s+by|powering|"
    r"customers?\s+(?:include|like|such\s+as)|clients?\s+(?:include|like|such\s+as)|"
    r"companies\s*(?:\(\s*including|like|such\s+as|including)|"
    r"organizations?\s+(?:like|such\s+as|including)|"
    r"platforms?\s+(?:already\s+)?using\s+\w+\s+include|"
    r"the\s+likes\s+of|largest\s+\w+\s+providers?\s+in\s+[^.]{0,40}including|"
    r"choice\s+for\s+more\s+than\s+[\d,]+\s+companies)",
    re.IGNORECASE,
)

# Негативний контекст для омонімічних абревіатур (SAP security clearance, PHP Philippine Peso)
TECH_NEGATIVE_CONTEXT: Dict[str, re.Pattern[str]] = {
    "SAP": re.compile(
        r"\b(?:sci|ts/sci|clearance|collateral|special\s+access|reinvestigation|classified|top\s+secret|an\s+sap\s+company)\b",
        re.IGNORECASE,
    ),
    "PHP": re.compile(
        r"₱|\bpesos?\b|\bphilippine\b|\d[\d,.\s]*\s*php\b|\bphp\s*\d[\d,.]*",
        re.IGNORECASE,
    ),
}

# Суворі патерни прямого внутрішнього володіння стеком (currently_used)
STRONG_INTERNAL_STACK_BEFORE_RE = re.compile(
    r"(?:(?<!everything\s)\bwe\s+use\b|\bour\s+(?:tech\s+|technology\s+|data\s+|modern\s+)?stack\b|"
    r"\bour\s+stack\s+includes\b|\btechnologies\s+we\s+use\b|"
    r"\bpart\s+of\s+our\s+(?:tech\s+|technology\s+)?stack\b|"
    r"\bhosted\s+on\b|\bdeployed\s+on\b|\bin\s+our\s+(?:erp|crm|warehouse|infrastructure)\b|"
    r"\bmaster\s+data\s+maintenance\s+in\s+our\b|"
    r"\badminister(?:ing)?\s+(?:the|our)\s+(?:martech|crm|cx|erp|sales|data)\b|"
    r"\badminister\s+and\s+evolve\s+our\b|\bown\s+and\s+administer\s+the\b|"
    r"\bown\s+the\s+stack\b|\braw\s+data\s+in\b|\bdata\s+within\b|"
    r"\bkeep\s+\w+\s+stages\b|\bpipeline\s+hygiene\b|"
    r"\bwork\s+across\s+(?:the\s+stack\s+in|teams\s+using)\b|"
    r"\bwork\s+with\s+tools\s+like\b|\bour\s+shared\s+\w+\s+layer\b|"
    r"\blanguages\s*&\s*frameworks\s*:|\bdata\s*&\s*streaming\s*:|"
    r"\bcontainer\s*&\s*infrastructure\s*:|\btech\s+stack\s*:)",
    re.IGNORECASE,
)

STRONG_INTERNAL_STACK_AFTER_RE = re.compile(
    r"^(?:[\s,/&a-zA-Z0-9.+-]{0,35})\b(?:in\s+the\s+backend|for\s+employees|stages,\s+next\s+steps)\b",
    re.IGNORECASE,
)

# Бажана компетенція кандидата (preferred)
PREFERRED_SKILL_RE = re.compile(
    r"\b(?:nice[- ]to[- ]haves?|preferred|preference\s+for|bonus\s+(?:if|points?)|"
    r"a\s+plus|plus\s+if|ideal(?:ly)?|desirable|advantageous|optional|"
    r"familiarity\s+with|exposure\s+to)\b",
    re.IGNORECASE,
)

# Обов'язкова вимога до кандидата (required)
REQUIRED_HARD_OVERRIDE_RE = re.compile(
    r"\b(?:experience\s+(?:with|in|using|coding|building|integrating|working|owning)|"
    r"proficien(?:t|cy)\s+(?:with|in)|knowledge\s+of|"
    r"fluency\s+(?:with|in)|hands[- ]on|skills\s+in\s+one\s+or\s+more|"
    r"background\s+(?:with|in|working\s+with)|comfort(?:able)?\s+(?:with|working)|"
    r"expect\s+strong|strong\s+(?:ability|skills|coding|\w+\s+fundamentals)|"
    r"worked\s+with|accreditations?|certifications?|must\s+have|required)\b",
    re.IGNORECASE,
)

REQUIRED_SKILL_RE = re.compile(
    r"\b(?:experience\s+(?:with|in|using|coding|building|integrating|working|owning)|"
    r"proficien(?:t|cy)\s+(?:with|in)|knowledge\s+of|"
    r"fluency\s+(?:with|in)|hands[- ]on|skills\s+in\s+one\s+or\s+more|"
    r"background\s+(?:with|in|working\s+with)|comfort(?:able)?\s+(?:with|working)|"
    r"expect\s+strong|strong\s+(?:ability|skills|coding|\w+\s+fundamentals)|"
    r"worked\s+with|or\s+similar|e\.g\.|such\s+as|comparable|"
    r"accreditations?|certifications?|must\s+have|required)\b",
    re.IGNORECASE,
)

# Патерни минулого досвіду кандидата (відсікають хибні спрацювання buying_intent_signals)
PAST_EXPERIENCE_BEFORE_RE = re.compile(
    r"\b(?:experience\s+(?:owning|leading|driving|with|in|building|implementing|migrating|supporting|assisting)|"
    r"proven\s+(?:experience|track\s+record)|demonstrated\s+(?:expertise|experience)|"
    r"background\s+in|history\s+of|\bled\s+a\b|have\s+led|previously\s+(?:led|built|migrated)|"
    r"you'?ve\s+(?:built|led|migrated|implemented)|plus\s+if\s+you|bonus\s+if\s+you|"
    r"accreditations?|certifications?)\b",
    re.IGNORECASE,
)

# Заперечення перед проєктним тригером (напр. "This is not a greenfield build")
NEGATION_BEFORE_RE = re.compile(
    r"\b(?:not\s+(?:a|an|the)|isn'?t\s+(?:a|an)|no\s+longer|never\s+(?:a|an)|non[- ])\s*$",
    re.IGNORECASE,
)

SENTENCE_BREAK_RE = re.compile(r"[.!?]\s+")

# Вузькі проєктні тригери комерційного Buying Intent (тільки з прямою доказовою цитатою)
BUYING_INTENT_RULES: List[Tuple[str, re.Pattern[str], str]] = [
    (
        "CRM_IMPLEMENTATION_OR_MIGRATION",
        re.compile(
            r"\b(?:migrat(?:e|ing|ion)|implement(?:ing|ation)|roll(?:ing)?\s+out|transition(?:ing)?|evaluat(?:e|ing)\s+and\s+migrat(?:e|ing))\s+"
            r"(?:to|from|of|our|a\s+new)?\s*(?:salesforce|hubspot|crm(?:\s+platform|\s+system)?|salesforce\s+cpq)\b",
            re.IGNORECASE,
        ),
        "Potential demand for CRM implementation, data migration, or RevOps systems integration services.",
    ),
    (
        "ERP_FINANCE_MIGRATION",
        re.compile(
            r"\b(?:migrat(?:e|ing|ion)|implement(?:ing|ation)|roll(?:ing)?\s+out|transition(?:ing)?|evaluat(?:e|ing)\s+and\s+migrat(?:e|ing))\s+"
            r"(?:to|from|of|our|a\s+new)?\s*(?:workday|netsuite|sap|coupa|anaplan|erp(?:\s+platform|\s+system)?|p2p\s+platform)\b"
            r"|\bmigration\s+to\s+a\s+new\s+platform\s+such\s+as\s+(?:workday|netsuite|sap|coupa)\b",
            re.IGNORECASE,
        ),
        "Potential demand for ERP/finance migration consulting, implementation partners, or enterprise integration.",
    ),
    (
        "DATA_INFRASTRUCTURE_BUILD_OR_MIGRATION",
        re.compile(
            r"\b(?:migrat(?:e|ing|ion)|implement(?:ing|ation)|build(?:ing)?|architect(?:ing)?|moderniz(?:e|ing|ation))\s+"
            r"(?:to|of|our|the|a\s+new|a\s+first)?\s*(?:snowflake|bigquery|databricks|redshift|clickhouse|data\s+warehouse|data\s+platform|analytics\s+stack|modern\s+data\s+stack)\b",
            re.IGNORECASE,
        ),
        "Potential demand for data warehouse tooling, ETL/ELT connectors, or data engineering consulting.",
    ),
    (
        "MARTECH_MODERNIZATION",
        re.compile(
            r"\b(?:migrat(?:e|ing|ion)|implement(?:ing|ation)|roll(?:ing)?\s+out|overhaul(?:ing)?|moderniz(?:e|ing|ation))\s+"
            r"(?:to|of|our|a\s+new)?\s*(?:marketo|braze|klaviyo|customer\.io|iterable|segment|rudderstack|cdp|ga4|sgtm|martech\s+stack|marketing\s+automation(?:\s+platform)?)\b",
            re.IGNORECASE,
        ),
        "Potential demand for MarTech platforms, server-side tracking, CDP setup, or lifecycle agency services.",
    ),
    (
        "CLOUD_OR_SECURITY_MIGRATION",
        re.compile(
            r"\b(?:migrat(?:e|ing|ion)|transition(?:ing)?|roll(?:ing)?\s+out)\s+"
            r"(?:to|from|of|our)?\s*(?:aws|gcp|google\s+cloud|azure|kubernetes|terraform|okta|iam\s+configuration|zero[- ]trust|cloud\s+infrastructure)\b",
            re.IGNORECASE,
        ),
        "Potential demand for cloud migration, DevOps/IaC automation, or IAM/security modernization solutions.",
    ),
    (
        "REVOPS_OR_GREENFIELD_TRANSFORMATION",
        re.compile(
            r"\b(?:greenfield\s+(?:project|build|implementation|architecture|platform|system|migration)"
            r"|(?:build(?:ing)?|architect(?:ing)?|establish(?:ing)?)\s+(?:our|the|a)?\s*(?:new\s+|first\s+)?(?:revops|data|analytics|martech|crm|cloud|platform)\s+(?:stack|function|infrastructure|architecture)\s+from\s+scratch"
            r"|0[- ]to[- ]1\s+(?:platform|infrastructure|data|analytics|revops)\s+(?:build|rollout|implementation))\b",
            re.IGNORECASE,
        ),
        "Greenfield initiative indicating likely budget for new vendor evaluation, tooling, or implementation support.",
    ),
]

# Пріоритет 4-рівневої таксономії Tech Stack
MENTION_PRIORITY: Dict[str, int] = {
    "currently_used": 4,
    "required": 3,
    "preferred": 2,
    "mentioned": 1,
}


@dataclass
class TechMention:
    tech: str
    category: str
    mention_type: str  # currently_used | required | preferred | mentioned
    confidence: str    # high | medium | low
    snippet: str
    job_title: str
    job_url: str


@dataclass
class BuyingIntentMatch:
    signal: str
    commercial_relevance: str
    snippet: str
    job_title: str
    job_url: str
    posted_at: Optional[str]


@dataclass
class AnalyzedJob:
    raw: RawJob
    clean_text: str
    department: str
    seniority_level: str
    work_mode: str
    mentioned_technologies: List[str] = field(default_factory=list)
    tech_by_category: Dict[str, List[str]] = field(default_factory=dict)
    tech_mentions: Dict[str, TechMention] = field(default_factory=dict)
    salary_min: Optional[float] = None
    salary_max: Optional[float] = None
    salary_currency: Optional[str] = None
    salary_period: Optional[str] = None
    salary_type: Optional[str] = None
    salary_raw_text: Optional[str] = None
    has_migration_intent: bool = False
    migration_evidence_snippet: str = ""
    buying_intents: List[BuyingIntentMatch] = field(default_factory=list)
    posted_dt: Optional[datetime] = None


def clean_html_to_text(raw_html: str) -> str:
    """Швидко очищує HTML опису вакансії до чистого тексту."""
    if not raw_html:
        return ""
    text = raw_html
    if "<" in text and ">" in text:
        text = SCRIPT_STYLE_RE.sub(" ", text)
        text = HTML_TAG_RE.sub(" ", text)
    if "&" in text:
        text = html_lib.unescape(text)
    return WHITESPACE_RE.sub(" ", text).strip()


def _parse_iso_datetime(iso_str: Optional[str]) -> Optional[datetime]:
    if not iso_str:
        return None
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def is_posted_within_days(posted_dt: Optional[datetime], days: int) -> bool:
    """Перевіряє, чи опублікована вакансія за останні N днів."""
    if days <= 0:
        return True
    if posted_dt is None:
        return False
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    return posted_dt >= cutoff


def classify_department(title: str, department_raw: str) -> str:
    """Класифікує вакансію за нормалізованим відділом (пріоритет: назва ролі -> сирий відділ)."""
    for source in (title, department_raw):
        if not source:
            continue
        for dept_name, pattern in DEPARTMENT_RULES:
            if pattern.search(source):
                return dept_name
    return "Other"


def classify_seniority(title: str) -> str:
    """Визначає рівень ролі з назви вакансії."""
    if not title:
        return "Mid / IC"
    for level, pattern in SENIORITY_RULES:
        if pattern.search(title):
            return level
    return "Mid / IC"


def classify_work_mode(
    work_mode_raw: str,
    location_raw: str,
    title: str,
    clean_text: str,
) -> str:
    """Визначає формат роботи: Remote, Hybrid, On-site або Unspecified."""
    meta_text = " ".join(p for p in (work_mode_raw, location_raw, title) if p)

    if WORK_MODE_HYBRID_RE.search(meta_text):
        return "Hybrid"
    if WORK_MODE_REMOTE_RE.search(meta_text):
        return "Remote"
    if WORK_MODE_ONSITE_RE.search(meta_text):
        return "On-site"

    snippet = clean_text[:1500]
    if WORK_MODE_HYBRID_RE.search(snippet):
        return "Hybrid"
    if WORK_MODE_REMOTE_RE.search(snippet):
        return "Remote"
    if WORK_MODE_ONSITE_RE.search(snippet):
        return "On-site"

    return "Unspecified"


def _parse_amount(token: str) -> Optional[float]:
    cleaned = token.strip().lower()
    if not cleaned:
        return None
    multiplier = 1.0
    if cleaned.endswith("k"):
        multiplier = 1000.0
        cleaned = cleaned[:-1].strip()
        cleaned = cleaned.replace(",", "").replace(" ", "")
    else:
        # Прибираємо розділювачі тисяч (кома, пробіл, крапка перед 3 цифрами)
        cleaned = re.sub(r"[,.\s](?=\d{3}(?:\b|$))", "", cleaned)
    try:
        return float(cleaned) * multiplier
    except ValueError:
        return None


def _detect_salary_type(context_window: str) -> str:
    if SALARY_TYPE_OTE_RE.search(context_window):
        return "ote"
    if SALARY_TYPE_TOTAL_RE.search(context_window):
        return "total_compensation"
    if SALARY_TYPE_BASE_RE.search(context_window):
        return "base"
    return "unspecified"


def extract_salary(
    raw_job: RawJob,
    clean_text: str,
) -> Tuple[Optional[float], Optional[float], Optional[str], Optional[str], Optional[str], Optional[str]]:
    """
    Повертає (min, max, currency, period, salary_type, salary_raw_text).
    Комбінує нативні структуровані поля ATS та парсинг повного тексту вакансії.
    """
    if raw_job.salary_min or raw_job.salary_max:
        raw_txt = raw_job.raw_compensation_text.strip()
        if not raw_txt:
            cur_str = raw_job.salary_currency or "USD"
            lo = f"{int(round(raw_job.salary_min)):,}" if raw_job.salary_min else ""
            hi = f"{int(round(raw_job.salary_max)):,}" if raw_job.salary_max else ""
            raw_txt = f"{cur_str} {lo}-{hi} ({raw_job.salary_period or 'yearly'})".strip()
        sal_type = _detect_salary_type(raw_txt)
        return (
            raw_job.salary_min,
            raw_job.salary_max,
            raw_job.salary_currency or "USD",
            raw_job.salary_period or "yearly",
            sal_type,
            raw_txt,
        )

    search_blob = f"{raw_job.raw_compensation_text} {clean_text}".strip()
    for pattern in (SALARY_RANGE_RE, SALARY_RANGE_POST_CUR_RE):
        for match in pattern.finditer(search_blob):
            cur_raw = match.group("cur").strip().upper()
            currency = CURRENCY_SYMBOL_MAP.get(cur_raw, cur_raw)
            val_min = _parse_amount(match.group("min"))
            val_max = _parse_amount(match.group("max"))
            if val_min is None or val_max is None or val_min > val_max:
                continue

            period_raw = (match.group("period") or "").lower()
            if period_raw in {"hour", "hr"}:
                period = "hourly"
                if not (15 <= val_min <= 500 and val_max <= 600):
                    continue
            elif period_raw in {"month", "mo"}:
                period = "monthly"
                if not (1000 <= val_min <= 80000 and val_max <= 100000):
                    continue
            else:
                period = "yearly"
                if not (20000 <= val_min <= 1000000 and val_max <= 1500000):
                    continue

            ctx_left = max(0, match.start() - 45)
            ctx_right = min(len(search_blob), match.end() + 45)
            context_window = search_blob[ctx_left:ctx_right]
            sal_type = _detect_salary_type(context_window)
            raw_snippet = _extract_snippet(search_blob, match.start(), match.end(), radius=35)

            return (round(val_min, 2), round(val_max, 2), currency, period, sal_type, raw_snippet)

    return (None, None, None, None, None, None)


def _extract_snippet(text: str, start: int, end: int, radius: int = 65) -> str:
    left = max(0, start - radius)
    right = min(len(text), end + radius)
    snippet = text[left:right].strip()
    if left > 0:
        snippet = "..." + snippet
    if right < len(text):
        snippet = snippet + "..."
    return snippet


def _build_self_brand_tokens(company_name: str, domain: str) -> Set[str]:
    tokens: Set[str] = set()
    if company_name:
        norm_name = re.sub(r"[^a-z0-9]", "", company_name.lower())
        if len(norm_name) >= 3:
            tokens.add(norm_name)
    if domain:
        clean_dom = domain.lower().split("(")[0].strip()
        root = clean_dom.split(".")[0]
        norm_root = re.sub(r"[^a-z0-9]", "", root)
        if len(norm_root) >= 3:
            tokens.add(norm_root)
    return tokens


def _is_self_brand_tech(tech_name: str, self_tokens: Set[str]) -> bool:
    if not self_tokens:
        return False

    norm_full = re.sub(r"[^a-z0-9]", "", tech_name.lower())
    if norm_full in self_tokens:
        return True

    parts = re.split(r"[/()]+", tech_name.lower())
    for part in parts:
        cleaned_part = re.sub(r"[^a-z0-9\s]", "", part).strip()
        if not cleaned_part:
            continue
        collapsed = cleaned_part.replace(" ", "")
        if collapsed in self_tokens:
            return True
        first_word = cleaned_part.split()[0]
        if len(first_word) >= 4 and first_word in self_tokens:
            return True

    return False


def _classify_tech_context(
    tech_name: str,
    text: str,
    start: int,
    end: int,
) -> Optional[Tuple[str, str]]:
    """
    4-рівнева класифікація контексту згадки технології:
    - None: клієнтський шум або омонімічна абревіатура.
    - ('currently_used', 'high'): пряме підтвердження внутрішнього стеку.
    - ('preferred', 'medium'): бажана / bonus компетенція кандидата.
    - ('required', 'medium'): обов'язкова вимога до кандидата.
    - ('mentioned', 'low'): загальна згадка.
    """
    before_window = text[max(0, start - 130) : start]
    after_window = text[end : min(len(text), end + 50)]
    around_window = text[max(0, start - 100) : min(len(text), end + 80)]

    if CUSTOMER_NOISE_BEFORE_RE.search(before_window):
        return None

    neg_re = TECH_NEGATIVE_CONTEXT.get(tech_name)
    if neg_re and neg_re.search(around_window):
        return None

    # 1. Пряме підтвердження внутрішнього стеку (currently_used)
    internal_matches = list(STRONG_INTERNAL_STACK_BEFORE_RE.finditer(before_window))
    if internal_matches:
        last_internal = internal_matches[-1]
        between = before_window[last_internal.end() :]
        if (
            not SENTENCE_BREAK_RE.search(between)
            and not REQUIRED_HARD_OVERRIDE_RE.search(between)
            and not PREFERRED_SKILL_RE.search(between)
        ):
            return ("currently_used", "high")

    if STRONG_INTERNAL_STACK_AFTER_RE.search(after_window):
        return ("currently_used", "high")

    # 2. Бажана компетенція (preferred)
    if PREFERRED_SKILL_RE.search(before_window) or PREFERRED_SKILL_RE.search(after_window):
        return ("preferred", "medium")

    # 3. Вимога до кандидата (required)
    if REQUIRED_SKILL_RE.search(before_window) or REQUIRED_SKILL_RE.search(after_window):
        return ("required", "medium")

    return ("mentioned", "low")


def extract_technologies(
    title: str,
    clean_text: str,
    job_url: str,
    *,
    company_name: str = "",
    domain: str = "",
) -> Tuple[List[str], Dict[str, List[str]], Dict[str, TechMention]]:
    """Витягує технології з 4-рівневою контекстною класифікацією та цитатами."""
    combined = f"{title}. {clean_text[:MAX_JD_CHARS_FOR_ANALYSIS]}".strip()
    if not combined:
        return ([], {}, {})

    self_tokens = _build_self_brand_tokens(company_name, domain)
    found_list: List[str] = []
    by_category: Dict[str, List[str]] = {}
    mentions: Dict[str, TechMention] = {}

    for category, tech_name, pattern in COMPILED_TECH_PATTERNS:
        if _is_self_brand_tech(tech_name, self_tokens):
            continue

        best_mention: Optional[TechMention] = None
        best_score = -1

        for m in pattern.finditer(combined):
            ctx = _classify_tech_context(tech_name, combined, m.start(), m.end())
            if ctx is None:
                continue
            mention_type, confidence = ctx
            score = MENTION_PRIORITY[mention_type]
            if score > best_score:
                best_score = score
                best_mention = TechMention(
                    tech=tech_name,
                    category=category,
                    mention_type=mention_type,
                    confidence=confidence,
                    snippet=_extract_snippet(combined, m.start(), m.end()),
                    job_title=title,
                    job_url=job_url,
                )
                if score == 4:
                    break

        if best_mention is not None and tech_name not in mentions:
            found_list.append(tech_name)
            by_category.setdefault(category, []).append(tech_name)
            mentions[tech_name] = best_mention

    return (found_list, by_category, mentions)


def _detect_buying_intents(
    combined_text: str,
    job_title: str,
    job_url: str,
    posted_at: Optional[str],
) -> List[BuyingIntentMatch]:
    """Виявляє вузькі проєктні сигнали комерційного попиту з прямою цитатою."""
    matches: List[BuyingIntentMatch] = []
    seen_codes: Set[str] = set()

    for code, pattern, relevance in BUYING_INTENT_RULES:
        for m in pattern.finditer(combined_text):
            before_window = combined_text[max(0, m.start() - 110) : m.start()]
            immediate_before = combined_text[max(0, m.start() - 25) : m.start()]
            after_window = combined_text[m.end() : min(len(combined_text), m.end() + 45)]
            if NEGATION_BEFORE_RE.search(immediate_before):
                continue
            if PAST_EXPERIENCE_BEFORE_RE.search(before_window):
                continue
            if re.search(r"\b(?:accreditations?|certifications?)\b", after_window, re.IGNORECASE):
                continue
            if code not in seen_codes:
                seen_codes.add(code)
                matches.append(
                    BuyingIntentMatch(
                        signal=code,
                        commercial_relevance=relevance,
                        snippet=_extract_snippet(combined_text, m.start(), m.end(), radius=75),
                        job_title=job_title,
                        job_url=job_url,
                        posted_at=posted_at,
                    )
                )
            break

    return matches


def _detect_active_migration_intent(combined_text: str) -> Tuple[bool, str]:
    for m in INTENT_MIGRATION_RE.finditer(combined_text):
        before_window = combined_text[max(0, m.start() - 110) : m.start()]
        immediate_before = combined_text[max(0, m.start() - 25) : m.start()]
        after_window = combined_text[m.end() : min(len(combined_text), m.end() + 45)]
        if NEGATION_BEFORE_RE.search(immediate_before):
            continue
        if PAST_EXPERIENCE_BEFORE_RE.search(before_window):
            continue
        if re.search(r"\b(?:accreditations?|certifications?)\b", after_window, re.IGNORECASE):
            continue
        return (True, _extract_snippet(combined_text, m.start(), m.end()))
    return (False, "")


def analyze_job(
    raw_job: RawJob,
    *,
    company_name: str = "",
    domain: str = "",
) -> AnalyzedJob:
    """Повний аналіз однієї вакансії."""
    clean_text = clean_html_to_text(raw_job.description_html)
    bounded_text = clean_text[:MAX_JD_CHARS_FOR_ANALYSIS]
    department = classify_department(raw_job.title, raw_job.department_raw)
    seniority = classify_seniority(raw_job.title)
    work_mode = classify_work_mode(
        raw_job.work_mode_raw,
        raw_job.location_raw,
        raw_job.title,
        bounded_text,
    )
    tech_list, tech_by_cat, tech_mentions = extract_technologies(
        raw_job.title,
        bounded_text,
        raw_job.job_url,
        company_name=company_name,
        domain=domain,
    )
    sal_min, sal_max, sal_cur, sal_period, sal_type, sal_raw = extract_salary(raw_job, clean_text)

    combined_for_intent = f"{raw_job.title}. {bounded_text}"
    has_migration, mig_snippet = _detect_active_migration_intent(combined_for_intent)
    buying_intents = _detect_buying_intents(
        combined_for_intent, raw_job.title, raw_job.job_url, raw_job.posted_at
    )
    if buying_intents and not has_migration:
        has_migration = True
        mig_snippet = buying_intents[0].snippet

    posted_dt = _parse_iso_datetime(raw_job.posted_at)

    return AnalyzedJob(
        raw=raw_job,
        clean_text=clean_text,
        department=department,
        seniority_level=seniority,
        work_mode=work_mode,
        mentioned_technologies=tech_list,
        tech_by_category=tech_by_cat,
        tech_mentions=tech_mentions,
        salary_min=sal_min,
        salary_max=sal_max,
        salary_currency=sal_cur,
        salary_period=sal_period,
        salary_type=sal_type,
        salary_raw_text=sal_raw,
        has_migration_intent=has_migration,
        migration_evidence_snippet=mig_snippet,
        buying_intents=buying_intents,
        posted_dt=posted_dt,
    )
