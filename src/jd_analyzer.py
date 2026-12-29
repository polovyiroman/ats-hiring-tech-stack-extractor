import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Set, Tuple

from bs4 import BeautifulSoup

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

# Regex для парсингу зарплатних вилок у тексті вакансій
# Приклади: "$140,000 - $180,000", "$120k–$150k", "€70,000 - €90,000", "£65k - £85k", "USD 150,000 - 190,000"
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


@dataclass
class AnalyzedJob:
    raw: RawJob
    clean_text: str
    department: str
    seniority_level: str
    work_mode: str
    mentioned_technologies: List[str] = field(default_factory=list)
    tech_by_category: Dict[str, List[str]] = field(default_factory=dict)
    tech_evidence: Dict[str, str] = field(default_factory=dict)
    salary_min: Optional[float] = None
    salary_max: Optional[float] = None
    salary_currency: Optional[str] = None
    salary_period: Optional[str] = None
    has_migration_intent: bool = False
    posted_dt: Optional[datetime] = None


def clean_html_to_text(raw_html: str) -> str:
    """Очищує HTML опису вакансії до читабельного тексту."""
    if not raw_html:
        return ""
    if "<" not in raw_html and ">" not in raw_html:
        return re.sub(r"\s+", " ", raw_html).strip()

    try:
        soup = BeautifulSoup(raw_html, "lxml")
    except Exception:
        soup = BeautifulSoup(raw_html, "html.parser")

    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()

    text = soup.get_text(separator=" ")
    return re.sub(r"\s+", " ", text).strip()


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

    # Перевіряємо початок тексту опису вакансії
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


def _extract_snippet(text: str, start: int, end: int, radius: int = 55) -> str:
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

    # Перевіряємо основні сегменти назви технології (напр. "Shopify Plus" -> "shopify", "Anthropic / Claude" -> "anthropic")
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


def extract_technologies(
    title: str,
    clean_text: str,
    *,
    company_name: str = "",
    domain: str = "",
) -> Tuple[List[str], Dict[str, List[str]], Dict[str, str]]:
    """Витягує технології з назви та тексту вакансії разом із цитатою-доказом (без самозгадок бренду)."""
    combined = f"{title}. {clean_text}".strip()
    if not combined:
        return ([], {}, {})

    self_tokens = _build_self_brand_tokens(company_name, domain)
    found_list: List[str] = []
    by_category: Dict[str, List[str]] = {}
    evidence: Dict[str, str] = {}

    for category, tech_name, pattern in COMPILED_TECH_PATTERNS:
        if _is_self_brand_tech(tech_name, self_tokens):
            continue
        m = pattern.search(combined)
        if not m:
            continue
        if tech_name not in evidence:
            found_list.append(tech_name)
            by_category.setdefault(category, []).append(tech_name)
            snippet = _extract_snippet(combined, m.start(), m.end())
            evidence[tech_name] = f'{tech_name} [in "{title}": "{snippet}"]'

    return (found_list, by_category, evidence)


def analyze_job(
    raw_job: RawJob,
    *,
    company_name: str = "",
    domain: str = "",
) -> AnalyzedJob:
    """Повний аналіз однієї вакансії."""
    clean_text = clean_html_to_text(raw_job.description_html)
    department = classify_department(raw_job.title, raw_job.department_raw)
    seniority = classify_seniority(raw_job.title)
    work_mode = classify_work_mode(
        raw_job.work_mode_raw,
        raw_job.location_raw,
        raw_job.title,
        clean_text,
    )
    tech_list, tech_by_cat, tech_ev = extract_technologies(
        raw_job.title,
        clean_text,
        company_name=company_name,
        domain=domain,
    )
    sal_min, sal_max, sal_cur, sal_period = extract_salary(raw_job, clean_text)
    has_migration = bool(INTENT_MIGRATION_RE.search(f"{raw_job.title} {clean_text}"))
    posted_dt = _parse_iso_datetime(raw_job.posted_at)

    return AnalyzedJob(
        raw=raw_job,
        clean_text=clean_text,
        department=department,
        seniority_level=seniority,
        work_mode=work_mode,
        mentioned_technologies=tech_list,
        tech_by_category=tech_by_cat,
        tech_evidence=tech_ev,
        salary_min=sal_min,
        salary_max=sal_max,
        salary_currency=sal_cur,
        salary_period=sal_period,
        has_migration_intent=has_migration,
        posted_dt=posted_dt,
    )
