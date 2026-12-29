import asyncio
import re
from typing import List, Optional, Set, Tuple
from urllib.parse import parse_qs, urljoin, urlparse

import tldextract
from curl_cffi.requests import AsyncSession

from .ats_clients import ATSBoardResult, fetch_ats_board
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
            r"jobs\.smartrecruiters\.com/([a-zA-Z0-9_.-]{2,60})",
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

# Службові сегменти URL, які не є слагами компаній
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
}

CAREERS_LINK_RE = re.compile(
    r'href=["\']([^"\']*(?:careers|jobs|join-us|work-with-us|hiring|vacancies|open-roles)[^"\']*)["\']',
    re.IGNORECASE,
)


def normalize_domain(raw_input: str) -> str:
    """Нормалізує URL або домен до чистого eTLD+1 (напр. 'https://www.linear.app/about' -> 'linear.app')."""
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
    if not base:
        return []

    candidates: List[str] = [base]
    no_hyphen = base.replace("-", "")
    if no_hyphen and no_hyphen not in candidates:
        candidates.append(no_hyphen)

    # Для доменів на кшталт linear.app або notion.so додаємо варіант із суфіксом лише якщо короткий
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

    # Greenhouse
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

    # Ashby
    if "ashbyhq.com" in host and path_parts:
        slug = path_parts[-1] if "job-board" in path_parts else path_parts[0]
        if slug.lower() not in INVALID_SLUGS:
            return ("ashby", slug)

    # Lever
    if "lever.co" in host and path_parts:
        slug = path_parts[2] if len(path_parts) >= 3 and path_parts[1] == "postings" else path_parts[0]
        if slug.lower() not in INVALID_SLUGS:
            return ("lever", slug)

    # Workable
    if "workable.com" in host and path_parts:
        slug = path_parts[0]
        if slug.lower() not in INVALID_SLUGS:
            return ("workable", slug)

    # SmartRecruiters
    if "smartrecruiters.com" in host and path_parts:
        slug = path_parts[2] if len(path_parts) >= 3 and path_parts[1] == "companies" else path_parts[0]
        if slug.lower() not in INVALID_SLUGS:
            return ("smartrecruiters", slug)

    # Recruitee
    if host.endswith(".recruitee.com"):
        slug = host.removesuffix(".recruitee.com").split(".")[-1]
        if slug and slug.lower() not in INVALID_SLUGS:
            return ("recruitee", slug)

    # Personio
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


async def _probe_direct_apis(
    session: AsyncSession,
    slugs: List[str],
    max_jobs: int,
) -> Optional[ATSBoardResult]:
    """Паралельно перевіряє публічні JSON/XML API 7 ATS для слага-кандидатів."""
    if not slugs:
        return None

    # Спочатку пробуємо головний слаг по всіх 7 провайдерах паралельно
    primary_slug = slugs[0]
    tasks = [
        fetch_ats_board(session, provider, primary_slug, max_jobs=max_jobs, probe_mode=True)
        for provider in SUPPORTED_ATS_PROVIDERS
    ]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    valid_boards: List[ATSBoardResult] = [
        r for r in results if isinstance(r, ATSBoardResult) and r.found
    ]

    # Якщо головний слаг не дав результату, перевіряємо додаткові слаги по топ-4 ATS
    if not valid_boards and len(slugs) > 1:
        secondary_tasks = [
            fetch_ats_board(session, provider, s, max_jobs=max_jobs, probe_mode=True)
            for s in slugs[1:]
            for provider in ("greenhouse", "ashby", "lever", "workable")
        ]
        sec_results = await asyncio.gather(*secondary_tasks, return_exceptions=True)
        valid_boards = [
            r for r in sec_results if isinstance(r, ATSBoardResult) and r.found
        ]

    if not valid_boards:
        return None

    # Обираємо борд із найбільшою кількістю активних вакансій
    best = max(valid_boards, key=lambda b: len(b.jobs))

    # Для SmartRecruiters у probe_mode ми не тягнули повні JD — довантажуємо деталі
    if best.provider == "smartrecruiters" and best.jobs:
        best = await fetch_ats_board(
            session, "smartrecruiters", best.slug, max_jobs=max_jobs, probe_mode=False
        )

    return best


async def _scan_careers_pages_for_ats(
    session: AsyncSession,
    domain: str,
    max_jobs: int,
    proxy_url: Optional[str] = None,
) -> Optional[ATSBoardResult]:
    """Fallback: перевіряє головну та /careers сторінки компанії на редіректи й embed-и ATS."""
    base_url = f"https://{domain}"
    urls_to_check: List[str] = [base_url] + [f"{base_url}{p}" for p in CAREERS_CANDIDATE_PATHS]
    checked: Set[str] = set()
    discovered_ats: List[Tuple[str, str]] = []

    req_kwargs = {"timeout": CAREERS_PAGE_TIMEOUT, "allow_redirects": True}
    if proxy_url:
        req_kwargs["proxy"] = proxy_url

    # Перевіряємо головну + обмежену кількість кар'єрних URL
    pages_checked = 0
    idx = 0
    while idx < len(urls_to_check) and pages_checked < MAX_CAREERS_PAGES_TO_CHECK + 1:
        url = urls_to_check[idx]
        idx += 1
        if url in checked:
            continue
        checked.add(url)
        pages_checked += 1

        try:
            resp = await session.get(url, **req_kwargs)
        except Exception:
            continue

        # 1. Перевіряємо фінальний URL після редіректу (часто /careers редіректить прямо на Greenhouse/Ashby)
        final_url = str(resp.url or "")
        direct_match = parse_ats_url(final_url)
        if direct_match:
            discovered_ats.insert(0, direct_match)
            break

        if resp.status_code != 200:
            continue

        body = resp.text or ""
        # 2. Шукаємо ATS-лінки/iframe у HTML
        html_matches = _extract_ats_from_html(body)
        if html_matches:
            discovered_ats.extend(html_matches)
            break

        # 3. Якщо це головна сторінка — дістаємо реальне посилання на сторінку кар'єри
        if url == base_url:
            for link_m in CAREERS_LINK_RE.finditer(body):
                href = link_m.group(1).strip()
                abs_href = urljoin(base_url, href)
                # Якщо посилання веде прямо на ATS
                ats_from_href = parse_ats_url(abs_href)
                if ats_from_href:
                    discovered_ats.insert(0, ats_from_href)
                    break
                if domain in abs_href and abs_href not in checked and abs_href not in urls_to_check:
                    urls_to_check.insert(1, abs_href)
            if discovered_ats:
                break

    # Пробуємо вивантажити знайдений ATS-борд
    seen_pairs: Set[Tuple[str, str]] = set()
    for provider, slug in discovered_ats:
        key = (provider, slug.lower())
        if key in seen_pairs:
            continue
        seen_pairs.add(key)
        board = await fetch_ats_board(session, provider, slug, max_jobs=max_jobs, probe_mode=False)
        if board.found:
            return board

    return None


async def discover_and_fetch_ats(
    session: AsyncSession,
    *,
    domain: Optional[str] = None,
    ats_url: Optional[str] = None,
    max_jobs: int = 150,
    proxy_url: Optional[str] = None,
) -> ATSBoardResult:
    """
    Головна точка входу discovery:
    1) Якщо передано прямий ats_url — одразу запитуємо відповідний ATS API.
    2) Інакше робимо швидкий паралельний API-пробінг по слагах домену.
    3) Якщо не знайдено — fallback-сканування /careers та головної сторінки.
    """
    if ats_url:
        parsed = parse_ats_url(ats_url)
        if parsed:
            provider, slug = parsed
            return await fetch_ats_board(session, provider, slug, max_jobs=max_jobs, probe_mode=False)
        return ATSBoardResult(
            provider="unknown",
            slug="",
            board_url=ats_url,
            found=False,
            error="Unrecognized ATS URL format",
        )

    clean_domain = normalize_domain(domain or "")
    if not clean_domain:
        return ATSBoardResult(
            provider="none",
            slug="",
            board_url="",
            found=False,
            error="Invalid or empty domain",
        )

    # Крок A: Швидкий прямий API-пробінг по слагах (нуль запитів до самого сайту)
    slugs = generate_candidate_slugs(clean_domain)
    board = await _probe_direct_apis(session, slugs, max_jobs=max_jobs)
    if board and board.found:
        return board

    # Крок B: Fallback через HTML сторінок /careers
    fallback_board = await _scan_careers_pages_for_ats(
        session, clean_domain, max_jobs=max_jobs, proxy_url=proxy_url
    )
    if fallback_board and fallback_board.found:
        return fallback_board

    return ATSBoardResult(
        provider="none",
        slug="",
        board_url="",
        found=False,
    )
