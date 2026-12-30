import asyncio
import re
from datetime import datetime, timezone
from typing import List, Optional, Set, Tuple
from urllib.parse import parse_qs, urljoin, urlparse

import tldextract
from curl_cffi.requests import AsyncSession

from .ats_clients import (
    ATSBoardResult,
    RequestTelemetry,
    fetch_ats_board,
    http_get_with_telemetry,
)
from .config import (
    CAREERS_CANDIDATE_PATHS,
    CAREERS_PAGE_TIMEOUT,
    MAX_CAREERS_PAGES_TO_CHECK,
    SUPPORTED_ATS_PROVIDERS,
)

# Regex-патерни для виявлення посилань/embed-ів на ATS у HTML-сторінках кар'єри
ATS_HTML_PATTERNS: List[Tuple[str, re.Pattern[str]]] = [
    (
        "greenhouse",
        re.compile(
            r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board\?for=|v1/boards/)?([a-zA-Z0-9_-]{2,60})",
            re.IGNORECASE,
        ),
    ),
    (
        "ashby",
        re.compile(
            r"jobs\.ashbyhq\.com/([a-zA-Z0-9_.-]{2,60})",
            re.IGNORECASE,
        ),
    ),
    (
        "lever",
        re.compile(
            r"jobs(?:\.eu)?\.lever\.co/([a-zA-Z0-9_.-]{2,60})",
            re.IGNORECASE,
        ),
    ),
    (
        "workable",
        re.compile(
            r"apply\.workable\.com/(?:j/)?([a-zA-Z0-9_-]{2,60})",
            re.IGNORECASE,
        ),
    ),
    (
        "smartrecruiters",
        re.compile(
            r"(?:jobs|careers)\.smartrecruiters\.com/([a-zA-Z0-9_.-]{2,60})",
            re.IGNORECASE,
        ),
    ),
    (
        "recruitee",
        re.compile(
            r"https?://([a-zA-Z0-9-]{2,60})\.recruitee\.com",
            re.IGNORECASE,
        ),
    ),
    (
        "personio",
        re.compile(
            r"https?://([a-zA-Z0-9-]{2,60})\.jobs\.personio\.(?:de|com)",
            re.IGNORECASE,
        ),
    ),
]

INVALID_SLUGS: Set[str] = {
    "embed",
    "job_board",
    "jobs",
    "api",
    "v1",
    "v0",
    "widget",
    "assets",
    "static",
    "cdn",
    "www",
    "app",
    "login",
    "signup",
    "apply",
    "careers",
    "boards",
    "company",
    "demo",
    "test",
    "example",
    "about",
    "pricing",
    "features",
    "contact",
    "blog",
    "customers",
    "product",
    "products",
    "solutions",
    "resources",
    "integrations",
    "security",
    "privacy",
    "terms",
    "support",
    "help",
    "docs",
    "partners",
    "press",
    "news",
    "events",
}

GENERIC_PROBE_BLOCKLIST: Set[str] = {
    "example",
    "test",
    "demo",
    "sample",
    "localhost",
    "invalid",
    "domain",
    "website",
    "company",
}

CAREERS_LINK_RE = re.compile(
    r'href=["\']([^"\']*(?:careers|jobs|join-us|work-with-us|hiring|vacancies|open-roles|lifeat)[^"\']*)["\']',
    re.IGNORECASE,
)


def normalize_domain(raw_input: str) -> str:
    """Нормалізує URL або домен до чистого eTLD+1."""
    text = (raw_input or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = f"https://{text}"
    parsed = urlparse(text)
    host = (parsed.hostname or "").lower().strip(".")
    if not host:
        return ""
    ext = tldextract.extract(host)
    if ext.domain and ext.suffix:
        return f"{ext.domain}.{ext.suffix}"
    return host.removeprefix("www.")


def derive_company_name_from_domain(domain: str) -> str:
    """Формує читабельну назву компанії з домену як fallback."""
    ext = tldextract.extract(domain)
    base = ext.domain or domain.split(".")[0]
    parts = re.split(r"[-_]+", base)
    return " ".join(p.capitalize() for p in parts if p)


def generate_candidate_slugs(domain: str) -> List[str]:
    """Генерує пріоритетний список слага-кандидатів для прямого API-пробінгу."""
    ext = tldextract.extract(domain)
    base = (ext.domain or "").lower().strip()
    if not base or base in GENERIC_PROBE_BLOCKLIST:
        return []

    candidates: List[str] = [base]
    no_hyphen = base.replace("-", "")
    if no_hyphen and no_hyphen not in candidates and no_hyphen not in GENERIC_PROBE_BLOCKLIST:
        candidates.append(no_hyphen)

    if ext.suffix in {"io", "ai", "app", "hq", "co"} and len(base) <= 12:
        combined = f"{no_hyphen}{ext.suffix}"
        if combined not in candidates:
            candidates.append(combined)

    return candidates[:3]


def parse_ats_url(url: str) -> Optional[Tuple[str, str]]:
    """Витягує (provider, slug) із прямого посилання на ATS-борд."""
    text = (url or "").strip()
    if not text:
        return None
    if "://" not in text:
        text = f"https://{text}"

    parsed = urlparse(text)
    host = (parsed.hostname or "").lower()
    path_parts = [p for p in parsed.path.split("/") if p]
    query = parse_qs(parsed.query)

    if "greenhouse.io" in host:
        if "for" in query and query["for"]:
            slug = query["for"][0].strip()
            if slug and slug.lower() not in INVALID_SLUGS:
                return ("greenhouse", slug)
        if path_parts:
            idx = 2 if len(path_parts) >= 3 and path_parts[0] == "v1" and path_parts[1] == "boards" else 0
            slug = path_parts[idx]
            if slug.lower() not in INVALID_SLUGS:
                return ("greenhouse", slug)

    if "ashbyhq.com" in host and path_parts:
        slug = path_parts[-1] if "job-board" in path_parts else path_parts[0]
        if slug.lower() not in INVALID_SLUGS:
            return ("ashby", slug)

    if "lever.co" in host and path_parts:
        slug = path_parts[2] if len(path_parts) >= 3 and path_parts[1] == "postings" else path_parts[0]
        if slug.lower() not in INVALID_SLUGS:
            return ("lever", slug)

    if "workable.com" in host and path_parts:
        slug = path_parts[0]
        if slug.lower() not in INVALID_SLUGS:
            return ("workable", slug)

    if "smartrecruiters.com" in host and path_parts:
        slug = path_parts[2] if len(path_parts) >= 3 and path_parts[1] == "companies" else path_parts[0]
        if slug.lower() not in INVALID_SLUGS:
            return ("smartrecruiters", slug)

    if host.endswith(".recruitee.com"):
        slug = host.removesuffix(".recruitee.com").split(".")[-1]
        if slug and slug.lower() not in INVALID_SLUGS:
            return ("recruitee", slug)

    if ".jobs.personio." in host:
        slug = host.split(".jobs.personio.")[0].split(".")[-1]
        if slug and slug.lower() not in INVALID_SLUGS:
            return ("personio", slug)

    return None


def _extract_ats_from_html(html_text: str) -> List[Tuple[str, str]]:
    """Знаходить усі згадки підтримуваних ATS-бордів у HTML-коді сторінки."""
    matches: List[Tuple[str, str]] = []
    seen: Set[Tuple[str, str]] = set()
    if not html_text:
        return matches

    for provider, pattern in ATS_HTML_PATTERNS:
        for m in pattern.finditer(html_text):
            slug = m.group(1).strip().strip("/")
            if not slug or slug.lower() in INVALID_SLUGS:
                continue
            key = (provider, slug.lower())
            if key not in seen:
                seen.add(key)
                matches.append((provider, slug))
    return matches


def _is_board_stale(board: ATSBoardResult, max_age_days: int = 365) -> bool:
    """Перевіряє, чи є борд покинутим архівом (усі вакансії з датами старші за max_age_days)."""
    if not board.jobs:
        return False

    now = datetime.now(timezone.utc)
    newest_dt: Optional[datetime] = None
    for job in board.jobs:
        if not job.posted_at:
            continue
        try:
            dt = datetime.fromisoformat(job.posted_at.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if newest_dt is None or dt > newest_dt:
                newest_dt = dt
        except ValueError:
            continue

    if newest_dt is None:
        return False
    return (now - newest_dt).days > max_age_days


def _has_active_jobs(board: ATSBoardResult, *, require_recent: bool = False) -> bool:
    if not (board.found and (len(board.jobs) > 0 or board.total_jobs_on_board > 0)):
        return False
    if require_recent and _is_board_stale(board, max_age_days=365):
        return False
    return True


async def _probe_direct_apis(
    session: AsyncSession,
    slugs: List[str],
    max_jobs: int,
    telemetry: Optional[RequestTelemetry],
) -> Tuple[Optional[ATSBoardResult], Optional[ATSBoardResult]]:
    """
    Паралельно перевіряє публічні API 7 ATS.
    Повертає (active_board, empty_verified_board).
    """
    if not slugs:
        return (None, None)

    primary_slug = slugs[0]
    tasks = [
        fetch_ats_board(session, provider, primary_slug, max_jobs=max_jobs, probe_mode=True, telemetry=telemetry)
        for provider in SUPPORTED_ATS_PROVIDERS
    ]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    active_boards: List[ATSBoardResult] = [
        r for r in results if isinstance(r, ATSBoardResult) and _has_active_jobs(r, require_recent=True)
    ]
    empty_boards: List[ATSBoardResult] = [
        r for r in results if isinstance(r, ATSBoardResult) and r.found and r.total_jobs_on_board == 0
    ]

    if not active_boards:
        extra_tasks = []
        for s in slugs[1:]:
            for provider in ("greenhouse", "ashby", "lever", "workable"):
                extra_tasks.append(
                    fetch_ats_board(session, provider, s, max_jobs=max_jobs, probe_mode=True, telemetry=telemetry)
                )
        # Корпоративні варіанти слага для SmartRecruiters (напр. BoschGroup, AristaNetworks)
        for suffix in ("group", "networks"):
            extra_tasks.append(
                fetch_ats_board(
                    session,
                    "smartrecruiters",
                    f"{primary_slug}{suffix}",
                    max_jobs=max_jobs,
                    probe_mode=True,
                    telemetry=telemetry,
                )
            )

        if extra_tasks:
            sec_results = await asyncio.gather(*extra_tasks, return_exceptions=True)
            active_boards = [
                r for r in sec_results if isinstance(r, ATSBoardResult) and _has_active_jobs(r, require_recent=True)
            ]

    if active_boards:
        best = max(active_boards, key=lambda b: max(b.total_jobs_on_board, len(b.jobs)))
        if best.provider == "smartrecruiters" and best.jobs:
            best = await fetch_ats_board(
                session, "smartrecruiters", best.slug, max_jobs=max_jobs, probe_mode=False, telemetry=telemetry
            )
        best.discovery_method = "direct_api_probe"
        return (best, None)

    empty_candidate = empty_boards[0] if empty_boards else None
    if empty_candidate is not None:
        empty_candidate.discovery_method = "direct_api_probe"
    return (None, empty_candidate)


def _is_related_careers_host(abs_url: str, domain: str, base_token: str) -> bool:
    """Дозволяє 1-hop перехід на субдомени та офіційні кар'єрні домени (напр. lifeatspotify.com, jobs.bosch.com)."""
    parsed = urlparse(abs_url)
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    if domain in host:
        return True
    if base_token and len(base_token) >= 4 and base_token in host:
        return True
    return False


async def _scan_careers_pages_for_ats(
    session: AsyncSession,
    domain: str,
    max_jobs: int,
    proxy_url: Optional[str] = None,
    telemetry: Optional[RequestTelemetry] = None,
) -> Optional[ATSBoardResult]:
    """Fallback: перевіряє головну, /careers сторінки та пов'язані кар'єрні портали на редіректи й embed-и ATS."""
    ext = tldextract.extract(domain)
    base_token = (ext.domain or "").lower()

    base_url = f"https://{domain}"
    urls_to_check: List[str] = [base_url] + [f"{base_url}{p}" for p in CAREERS_CANDIDATE_PATHS]
    if base_token and base_token not in GENERIC_PROBE_BLOCKLIST:
        urls_to_check.extend([f"https://careers.{domain}", f"https://jobs.{domain}"])

    checked: Set[str] = set()
    discovered_ats: List[Tuple[str, str]] = []

    pages_checked = 0
    max_pages = MAX_CAREERS_PAGES_TO_CHECK + 3
    idx = 0
    while idx < len(urls_to_check) and pages_checked < max_pages:
        url = urls_to_check[idx]
        idx += 1
        if url in checked:
            continue
        checked.add(url)
        pages_checked += 1

        resp = await http_get_with_telemetry(
            session,
            url,
            timeout=CAREERS_PAGE_TIMEOUT,
            telemetry=telemetry,
            retries=0,
            proxy_url=proxy_url,
            allow_redirects=True,
        )
        if resp is None:
            continue

        final_url = str(resp.url or "")
        direct_match = parse_ats_url(final_url)
        if direct_match:
            discovered_ats.insert(0, direct_match)
            break

        if resp.status_code != 200:
            continue

        body = resp.text or ""
        html_matches = _extract_ats_from_html(body)
        if html_matches:
            discovered_ats.extend(html_matches)
            break

        if pages_checked <= 3:
            for link_m in CAREERS_LINK_RE.finditer(body):
                href = link_m.group(1).strip()
                abs_href = urljoin(final_url or base_url, href)
                ats_from_href = parse_ats_url(abs_href)
                if ats_from_href:
                    discovered_ats.insert(0, ats_from_href)
                    break
                if (
                    abs_href.startswith("http")
                    and _is_related_careers_host(abs_href, domain, base_token)
                    and abs_href not in checked
                    and abs_href not in urls_to_check
                ):
                    urls_to_check.insert(idx, abs_href)
            if discovered_ats:
                break

    seen_pairs: Set[Tuple[str, str]] = set()
    empty_fallback: Optional[ATSBoardResult] = None
    for provider, slug in discovered_ats:
        key = (provider, slug.lower())
        if key in seen_pairs:
            continue
        seen_pairs.add(key)
        board = await fetch_ats_board(
            session, provider, slug, max_jobs=max_jobs, probe_mode=False, telemetry=telemetry
        )
        if board.found:
            board.discovery_method = "careers_html_fallback"
            if _has_active_jobs(board, require_recent=False):
                return board
            if empty_fallback is None:
                empty_fallback = board

    return empty_fallback


async def discover_and_fetch_ats(
    session: AsyncSession,
    *,
    domain: Optional[str] = None,
    ats_url: Optional[str] = None,
    max_jobs: int = 150,
    proxy_url: Optional[str] = None,
    telemetry: Optional[RequestTelemetry] = None,
) -> ATSBoardResult:
    """
    Головна точка входу discovery:
    1) Прямий ats_url -> одразу запитуємо ATS API.
    2) Паралельний API-пробінг (включно з корпоративними варіантами SmartRecruiters).
    3) Fallback-сканування /careers та пов'язаних кар'єрних порталів.
    4) Якщо нічого активного не знайдено, але API підтвердив порожній борд (0 вакансій) -> повертаємо його (no_open_jobs).
    """
    if ats_url:
        parsed = parse_ats_url(ats_url)
        if parsed:
            provider, slug = parsed
            board = await fetch_ats_board(
                session, provider, slug, max_jobs=max_jobs, probe_mode=False, telemetry=telemetry
            )
            board.discovery_method = "direct_url"
            return board
        return ATSBoardResult(
            provider="unknown",
            slug="",
            board_url=ats_url,
            discovery_method="direct_url",
            found=False,
            coverage_reason="not_found",
            error="Unrecognized ATS URL format",
        )

    clean_domain = normalize_domain(domain or "")
    if not clean_domain:
        return ATSBoardResult(
            provider="none",
            slug="",
            board_url="",
            discovery_method="none",
            found=False,
            coverage_reason="not_found",
            error="Invalid or empty domain",
        )

    slugs = generate_candidate_slugs(clean_domain)
    active_board, empty_probe_board = await _probe_direct_apis(
        session, slugs, max_jobs=max_jobs, telemetry=telemetry
    )
    if active_board and active_board.found:
        return active_board

    fallback_board = await _scan_careers_pages_for_ats(
        session, clean_domain, max_jobs=max_jobs, proxy_url=proxy_url, telemetry=telemetry
    )
    if fallback_board and fallback_board.found:
        return fallback_board

    if empty_probe_board and empty_probe_board.found:
        return empty_probe_board

    return ATSBoardResult(
        provider="none",
        slug="",
        board_url="",
        discovery_method="not_found",
        found=False,
        coverage_reason="not_found",
    )
