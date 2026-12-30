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

# Швидке очищення HTML без побудови важкого DOM-дерева BeautifulSoup
SCRIPT_STYLE_RE = re.compile(r"<(?:script|style|noscript)[^>]*>.*?</(?:script|style|noscript)>", re.IGNORECASE | re.DOTALL)
HTML_TAG_RE = re.compile(r"<[^>]+>")
WHITESPACE_RE = re.compile(r"\s+")
MAX_JD_CHARS_FOR_ANALYSIS: int = 12000

# Regex для парсингу зарплатних вилок у тексті вакансій
SALARY_RANGE_RE = re.compile(
    r"(?P<cur>\$|€|£|\bUSD\b|\bEUR\b|\bGBP\b|\bCAD\b|\bAUD\b)\s*"
    r"(?P<min>\d{2,3}(?:,\d{3})+|\d{2,3}(?:\.\d+)?\s?[kK])\s*"
    r"(?:to|-|–|—)\s*"
    r"(?:(?:\$|€|£|\bUSD\b|\bEUR\b|\bGBP\b|\bCAD\b|\bAUD\b)\s*)?"
    r"(?P<max>\d{2,3}(?:,\d{3})+|\d{2,3}(?:\.\d+)?\s?[kK])"
    r"(?:\s*(?:/|per\s+)?(?P<period>year|yr|annum|annual|annually|month|mo|hour|hr))?",
    re.IGNORECASE,
)

CURRENCY_SYMBOL_MAP: Dict[str, str] = {
    "$": "USD",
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

# Негативний контекст для омонімічних абревіатур (напр. SAP = Special Access Program або власник компанії)
TECH_NEGATIVE_CONTEXT: Dict[str, re.Pattern[str]] = {
    "SAP": re.compile(
        r"\b(?:sci|ts/sci|clearance|collateral|special\s+access|reinvestigation|classified|top\s+secret|an\s+sap\s+company)\b",
        re.IGNORECASE,
    ),
}

# Суворі патерни прямого внутрішнього володіння стеком (перевіряються ПЕРЕД згадкою технології)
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

# Вузькі патерни внутрішнього стеку, що стоять безпосередньо ПІСЛЯ згадки технології
STRONG_INTERNAL_STACK_AFTER_RE = re.compile(
    r"^(?:[\s,/&a-zA-Z0-9.+-]{0,35})\b(?:in\s+the\s+backend|for\s+employees|stages,\s+next\s+steps)\b",
    re.IGNORECASE,
)

# Жорсткі вимоги до кандидата (перебивають далекий internal_stack, якщо стоять ПІСЛЯ нього)
CANDIDATE_HARD_OVERRIDE_RE = re.compile(
    r"\b(?:experience\s+(?:with|in|using|coding|building|integrating|working|owning)|"
    r"proficien(?:t|cy)\s+(?:with|in)|familiarity\s+with|knowledge\s+of|"
    r"fluency\s+(?:with|in)|hands[- ]on|skills\s+in\s+one\s+or\s+more|"
    r"background\s+(?:with|in|working\s+with)|comfort(?:able)?\s+(?:with|working)|"
    r"expect\s+strong|strong\s+(?:ability|skills|coding|\w+\s+fundamentals)|"
    r"nice[- ]to[- ]haves?|preferred|bonus\s+if|"
    r"exposure\s+to|worked\s+with|accreditations?|certifications?)\b",
    re.IGNORECASE,
)

# Повні маркери вимог до кандидата (включно з переліками 'such as', 'e.g.', 'or similar')
CANDIDATE_SKILL_RE = re.compile(
    r"\b(?:experience\s+(?:with|in|using|coding|building|integrating|working|owning)|"
    r"proficien(?:t|cy)\s+(?:with|in)|familiarity\s+with|knowledge\s+of|"
    r"fluency\s+(?:with|in)|hands[- ]on|skills\s+in\s+one\s+or\s+more|"
    r"background\s+(?:with|in|working\s+with)|comfort(?:able)?\s+(?:with|working)|"
    r"expect\s+strong|strong\s+(?:ability|skills|coding|\w+\s+fundamentals)|"
    r"nice[- ]to[- ]haves?|preferred|bonus\s+if|"
    r"exposure\s+to|worked\s+with|or\s+similar|e\.g\.|such\s+as|comparable|"
    r"accreditations?|certifications?)\b",
    re.IGNORECASE,
)

# Патерни минулого досвіду кандидата (відсікають хибні спрацювання MIGRATION_OR_GREENFIELD_PROJECT)
PAST_EXPERIENCE_BEFORE_RE = re.compile(
    r"\b(?:experience\s+(?:owning|leading|driving|with|in|building)|"
    r"proven\s+(?:experience|track\s+record)|demonstrated\s+(?:expertise|experience)|"
    r"background\s+in|history\s+of|\bled\s+a\b|have\s+led|"
    r"you'?ve\s+(?:built|led|migrated)|plus\s+if\s+you|bonus\s+if\s+you|"
    r"accreditations?|certifications?)\b",
    re.IGNORECASE,
)

SENTENCE_BREAK_RE = re.compile(r"[.!?]\s+")

MENTION_PRIORITY: Dict[str, int] = {
    "internal_stack": 3,
    "candidate_skill": 2,
    "general_mention": 1,
}


@dataclass
class TechMention:
    tech: str
    category: str
    mention_type: str  # internal_stack | candidate_skill | general_mention
    confidence: str    # high | medium | low
    snippet: str
    job_title: str
    job_url: str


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
    has_migration_intent: bool = False
    migration_evidence_snippet: str = ""
    posted_dt: Optional[datetime] = None


def clean_html_to_text(raw_html: str) -> str:
    """Швидко очищує HTML опису вакансії до чистого тексту (без важкого DOM-парсингу)."""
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
    cleaned = token.strip().replace(",", "").lower()
    if not cleaned:
        return None
    multiplier = 1.0
    if cleaned.endswith("k"):
        multiplier = 1000.0
        cleaned = cleaned[:-1].strip()
    try:
        return float(cleaned) * multiplier
    except ValueError:
        return None


def extract_salary(
    raw_job: RawJob,
    clean_text: str,
) -> Tuple[Optional[float], Optional[float], Optional[str], Optional[str]]:
    """Повертає (min, max, currency, period), комбінуючи нативні дані ATS і парсинг тексту JD."""
    if raw_job.salary_min or raw_job.salary_max:
        return (
            raw_job.salary_min,
            raw_job.salary_max,
            raw_job.salary_currency or "USD",
            raw_job.salary_period or "yearly",
        )

    search_blob = f"{raw_job.raw_compensation_text} {clean_text}"
    for match in SALARY_RANGE_RE.finditer(search_blob):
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

        return (round(val_min, 2), round(val_max, 2), currency, period)

    return (None, None, None, None)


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
    """Формує набір нормалізованих токенів власного бренду компанії для фільтрації самозгадок."""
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
    """Повертає True, якщо технологія є власним продуктом/брендом компанії, яку ми скануємо."""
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
    Класифікує контекст згадки технології:
    - Повертає None для клієнтського шуму та омонімічних абревіатур (напр. SAP clearance).
    - Інакше повертає (mention_type, confidence).
    """
    before_window = text[max(0, start - 130) : start]
    after_window = text[end : min(len(text), end + 50)]
    around_window = text[max(0, start - 100) : min(len(text), end + 80)]

    # 1. Відсікаємо згадки клієнтів у секції "About Us"
    if CUSTOMER_NOISE_BEFORE_RE.search(before_window):
        return None

    # 2. Відсікаємо специфічні омонімічні хибні спрацювання (напр. SAP clearance / an SAP company)
    neg_re = TECH_NEGATIVE_CONTEXT.get(tech_name)
    if neg_re and neg_re.search(around_window):
        return None

    # 3. Пряме підтвердження внутрішнього стеку (беремо найближчий збіг перед технологією)
    internal_matches = list(STRONG_INTERNAL_STACK_BEFORE_RE.finditer(before_window))
    if internal_matches:
        last_internal = internal_matches[-1]
        between = before_window[last_internal.end() :]
        if not SENTENCE_BREAK_RE.search(between) and not CANDIDATE_HARD_OVERRIDE_RE.search(between):
            return ("internal_stack", "high")

    if STRONG_INTERNAL_STACK_AFTER_RE.search(after_window):
        return ("internal_stack", "high")

    # 4. Вимога до кандидата / бажана навичка
    if CANDIDATE_SKILL_RE.search(before_window) or CANDIDATE_SKILL_RE.search(after_window):
        return ("candidate_skill", "medium")

    return ("general_mention", "low")


def extract_technologies(
    title: str,
    clean_text: str,
    job_url: str,
    *,
    company_name: str = "",
    domain: str = "",
) -> Tuple[List[str], Dict[str, List[str]], Dict[str, TechMention]]:
    """
    Витягує технології з контекстною класифікацією, відсікаючи клієнтський шум,
    омонімічні абревіатури та самозгадки бренду.
    """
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
                if score == 3:
                    break

        if best_mention is not None and tech_name not in mentions:
            found_list.append(tech_name)
            by_category.setdefault(category, []).append(tech_name)
            mentions[tech_name] = best_mention

    return (found_list, by_category, mentions)


def _detect_active_migration_intent(combined_text: str) -> Tuple[bool, str]:
    """
    Визначає активний проєкт міграції / впровадження, відсікаючи вимоги
    щодо минулого досвіду кандидата ('Led a migration...', 'Experience owning 0 to 1...').
    """
    for m in INTENT_MIGRATION_RE.finditer(combined_text):
        before_window = combined_text[max(0, m.start() - 110) : m.start()]
        after_window = combined_text[m.end() : min(len(combined_text), m.end() + 45)]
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
    sal_min, sal_max, sal_cur, sal_period = extract_salary(raw_job, bounded_text)

    combined_for_intent = f"{raw_job.title}. {bounded_text}"
    has_migration, mig_snippet = _detect_active_migration_intent(combined_for_intent)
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
        has_migration_intent=has_migration,
        migration_evidence_snippet=mig_snippet,
        posted_dt=posted_dt,
    )
