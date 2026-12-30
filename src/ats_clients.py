import asyncio
import html
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from curl_cffi.requests import AsyncSession

from .config import ATS_PROBE_TIMEOUT, DEFAULT_HTTP_TIMEOUT

TRANSIENT_HTTP_STATUSES = {429, 500, 502, 503, 504}


@dataclass
class RequestTelemetry:
    """Лічильник HTTP-запитів, повторних спроб і помилок для прозорої економіки запуску."""
    requests_total: int = 0
    retries_total: int = 0
    failed_total: int = 0

    def to_dict(self) -> Dict[str, int]:
        return {
            "http_requests_total": self.requests_total,
            "http_retries_total": self.retries_total,
            "http_failed_total": self.failed_total,
        }


@dataclass
class RawJob:
    job_id: str
    title: str
    department_raw: str = ""
    location_raw: str = ""
    work_mode_raw: str = ""
    description_html: str = ""
    job_url: str = ""
    posted_at: Optional[str] = None
    salary_min: Optional[float] = None
    salary_max: Optional[float] = None
    salary_currency: Optional[str] = None
    salary_period: Optional[str] = None
    raw_compensation_text: str = ""


@dataclass
class ATSBoardResult:
    provider: str
    slug: str
    board_url: str
    company_name: str = ""
    jobs: List[RawJob] = field(default_factory=list)
    total_jobs_on_board: int = 0
    discovery_method: str = ""
    found: bool = False
    truncated: bool = False
    coverage_reason: str = "complete"  # complete | max_jobs_limit | ats_api_cap | not_found
    error: Optional[str] = None


async def http_get_with_telemetry(
    session: AsyncSession,
    url: str,
    *,
    timeout: float,
    telemetry: Optional[RequestTelemetry] = None,
    retries: int = 0,
    proxy_url: Optional[str] = None,
    allow_redirects: bool = True,
) -> Optional[Any]:
    """Виконує GET-запит із підрахунком телеметрії та безпечними retry на 429/5xx/timeout."""
    req_kwargs: Dict[str, Any] = {"timeout": timeout, "allow_redirects": allow_redirects}
    if proxy_url:
        req_kwargs["proxy"] = proxy_url

    attempts = max(1, retries + 1)
    last_resp = None

    for attempt in range(attempts):
        if telemetry is not None:
            telemetry.requests_total += 1
            if attempt > 0:
                telemetry.retries_total += 1
        try:
            resp = await session.get(url, **req_kwargs)
            last_resp = resp
            if resp.status_code in TRANSIENT_HTTP_STATUSES and attempt < attempts - 1:
                await asyncio.sleep(0.5 * (attempt + 1))
                continue
            if resp.status_code >= 500 or resp.status_code == 429:
                if telemetry is not None:
                    telemetry.failed_total += 1
            return resp
        except Exception:
            if attempt < attempts - 1:
                await asyncio.sleep(0.4 * (attempt + 1))
                continue
            if telemetry is not None:
                telemetry.failed_total += 1
            return None

    return last_resp


def _slice_limit(max_jobs: int) -> Optional[int]:
    """Повертає None при max_jobs <= 0 (без ліміту — повний збір)."""
    return None if max_jobs <= 0 else max_jobs


def _resolve_coverage_meta(fetched: int, total: int, max_jobs: int) -> Tuple[bool, str]:
    if total <= 0:
        return (False, "complete")
    if fetched >= total:
        return (False, "complete")
    if max_jobs > 0 and total > max_jobs and fetched >= max_jobs:
        return (True, "max_jobs_limit")
    return (True, "ats_api_cap")


def _to_iso_utc(value: Any) -> Optional[str]:
    """Нормалізує timestamp (ms/sec) або ISO-рядок до UTC ISO 8601."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        except (ValueError, OSError, OverflowError):
            return None
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        try:
            if cleaned.endswith("Z"):
                dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
            else:
                dt = datetime.fromisoformat(cleaned)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        except ValueError:
            for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S UTC"):
                try:
                    dt = datetime.strptime(cleaned, fmt).replace(tzinfo=timezone.utc)
                    return dt.isoformat().replace("+00:00", "Z")
                except ValueError:
                    continue
    return None


def _safe_float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        num = float(value)
        return num if num > 0 else None
    except (TypeError, ValueError):
        return None


def _build_board_url(provider: str, slug: str) -> str:
    mapping = {
        "greenhouse": f"https://boards.greenhouse.io/{slug}",
        "ashby": f"https://jobs.ashbyhq.com/{slug}",
        "lever": f"https://jobs.lever.co/{slug}",
        "workable": f"https://apply.workable.com/{slug}/",
        "smartrecruiters": f"https://jobs.smartrecruiters.com/{slug}",
        "recruitee": f"https://{slug}.recruitee.com/",
        "personio": f"https://{slug}.jobs.personio.de/",
    }
    return mapping.get(provider, "")


async def _fetch_greenhouse(
    session: AsyncSession,
    slug: str,
    timeout: float,
    max_jobs: int,
    telemetry: Optional[RequestTelemetry],
    retries: int,
) -> ATSBoardResult:
    board_url = _build_board_url("greenhouse", slug)
    api_url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
    try:
        resp = await http_get_with_telemetry(
            session, api_url, timeout=timeout, telemetry=telemetry, retries=retries
        )
        if resp is None or resp.status_code != 200:
            return ATSBoardResult("greenhouse", slug, board_url, found=False, coverage_reason="not_found")
        data = resp.json()
        if not isinstance(data, dict) or "jobs" not in data:
            return ATSBoardResult("greenhouse", slug, board_url, found=False, coverage_reason="not_found")

        all_items = data.get("jobs") or []
        total_on_board = len(all_items)
        lim = _slice_limit(max_jobs)

        raw_jobs: List[RawJob] = []
        for item in all_items[:lim]:
            if not isinstance(item, dict):
                continue
            depts = [d.get("name", "") for d in (item.get("departments") or []) if isinstance(d, dict) and d.get("name")]
            loc = item.get("location") or {}
            loc_name = loc.get("name", "") if isinstance(loc, dict) else ""
            content = html.unescape(item.get("content") or "")
            posted = _to_iso_utc(item.get("first_published") or item.get("updated_at"))
            raw_jobs.append(
                RawJob(
                    job_id=str(item.get("id", "")),
                    title=(item.get("title") or "").strip(),
                    department_raw=", ".join(depts),
                    location_raw=loc_name.strip(),
                    description_html=content,
                    job_url=(item.get("absolute_url") or board_url).strip(),
                    posted_at=posted,
                )
            )
        truncated, reason = _resolve_coverage_meta(len(raw_jobs), total_on_board, max_jobs)
        return ATSBoardResult(
            "greenhouse",
            slug,
            board_url,
            jobs=raw_jobs,
            total_jobs_on_board=total_on_board,
            found=True,
            truncated=truncated,
            coverage_reason=reason,
        )
    except Exception as exc:
        return ATSBoardResult("greenhouse", slug, board_url, found=False, coverage_reason="not_found", error=str(exc))


async def _fetch_ashby(
    session: AsyncSession,
    slug: str,
    timeout: float,
    max_jobs: int,
    telemetry: Optional[RequestTelemetry],
    retries: int,
) -> ATSBoardResult:
    board_url = _build_board_url("ashby", slug)
    api_url = f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true"
    try:
        resp = await http_get_with_telemetry(
            session, api_url, timeout=timeout, telemetry=telemetry, retries=retries
        )
        if resp is None or resp.status_code != 200:
            return ATSBoardResult("ashby", slug, board_url, found=False, coverage_reason="not_found")
        data = resp.json()
        if not isinstance(data, dict) or "jobs" not in data:
            return ATSBoardResult("ashby", slug, board_url, found=False, coverage_reason="not_found")

        all_items = [j for j in (data.get("jobs") or []) if isinstance(j, dict) and j.get("isListed", True) is not False]
        total_on_board = len(all_items)
        lim = _slice_limit(max_jobs)

        raw_jobs: List[RawJob] = []
        for item in all_items[:lim]:
            dept = " / ".join(
                p for p in (item.get("department"), item.get("team")) if isinstance(p, str) and p.strip()
            )
            workplace = (item.get("workplaceType") or "").strip()
            if not workplace and item.get("isRemote") is True:
                workplace = "Remote"

            sal_min: Optional[float] = None
            sal_max: Optional[float] = None
            sal_cur: Optional[str] = None
            sal_period: Optional[str] = None
            comp_text = ""

            comp = item.get("compensation")
            if isinstance(comp, dict):
                comp_text = (comp.get("compensationTierSummary") or "").strip()
                components = comp.get("summaryComponents") or []
                for c in components:
                    if isinstance(c, dict) and str(c.get("compensationType", "")).lower() == "salary":
                        sal_min = _safe_float(c.get("minValue"))
                        sal_max = _safe_float(c.get("maxValue"))
                        sal_cur = (c.get("currencyCode") or "").upper() or None
                        interval = str(c.get("interval") or "").lower()
                        if "year" in interval:
                            sal_period = "yearly"
                        elif "month" in interval:
                            sal_period = "monthly"
                        elif "hour" in interval:
                            sal_period = "hourly"
                        break

            raw_jobs.append(
                RawJob(
                    job_id=str(item.get("id", "")),
                    title=(item.get("title") or "").strip(),
                    department_raw=dept,
                    location_raw=(item.get("location") or "").strip(),
                    work_mode_raw=workplace,
                    description_html=item.get("descriptionHtml") or item.get("descriptionPlain") or "",
                    job_url=(item.get("jobUrl") or board_url).strip(),
                    posted_at=_to_iso_utc(item.get("publishedAt")),
                    salary_min=sal_min,
                    salary_max=sal_max,
                    salary_currency=sal_cur,
                    salary_period=sal_period,
                    raw_compensation_text=comp_text,
                )
            )
        truncated, reason = _resolve_coverage_meta(len(raw_jobs), total_on_board, max_jobs)
        return ATSBoardResult(
            "ashby",
            slug,
            board_url,
            jobs=raw_jobs,
            total_jobs_on_board=total_on_board,
            found=True,
            truncated=truncated,
            coverage_reason=reason,
        )
    except Exception as exc:
        return ATSBoardResult("ashby", slug, board_url, found=False, coverage_reason="not_found", error=str(exc))


async def _fetch_lever(
    session: AsyncSession,
    slug: str,
    timeout: float,
    max_jobs: int,
    telemetry: Optional[RequestTelemetry],
    retries: int,
) -> ATSBoardResult:
    board_url = _build_board_url("lever", slug)
    api_url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
    try:
        resp = await http_get_with_telemetry(
            session, api_url, timeout=timeout, telemetry=telemetry, retries=retries
        )
        if resp is None or resp.status_code != 200:
            return ATSBoardResult("lever", slug, board_url, found=False, coverage_reason="not_found")
        data = resp.json()
        if not isinstance(data, list):
            return ATSBoardResult("lever", slug, board_url, found=False, coverage_reason="not_found")

        total_on_board = len(data)
        lim = _slice_limit(max_jobs)
        raw_jobs: List[RawJob] = []
        for item in data[:lim]:
            if not isinstance(item, dict):
                continue
            cats = item.get("categories") or {}
            dept = " / ".join(
                p for p in (cats.get("department"), cats.get("team")) if isinstance(p, str) and p.strip()
            )
            loc_raw = (cats.get("location") or "").strip()
            workplace = (item.get("workplaceType") or "").strip()

            html_parts = [item.get("description") or ""]
            for lst in item.get("lists") or []:
                if isinstance(lst, dict):
                    html_parts.append(f"<h3>{lst.get('text', '')}</h3>{lst.get('content', '')}")
            if item.get("additional"):
                html_parts.append(str(item.get("additional")))

            sal_range = item.get("salaryRange") or {}
            sal_min = _safe_float(sal_range.get("min")) if isinstance(sal_range, dict) else None
            sal_max = _safe_float(sal_range.get("max")) if isinstance(sal_range, dict) else None
            sal_cur = (sal_range.get("currency") or "").upper() or None if isinstance(sal_range, dict) else None
            sal_interval = str(sal_range.get("interval") or "").lower() if isinstance(sal_range, dict) else ""
            sal_period = "yearly" if "year" in sal_interval else ("hourly" if "hour" in sal_interval else None)
            raw_sal_desc = (item.get("salaryDescriptionPlain") or item.get("salaryDescription") or "").strip()

            raw_jobs.append(
                RawJob(
                    job_id=str(item.get("id", "")),
                    title=(item.get("text") or "").strip(),
                    department_raw=dept,
                    location_raw=loc_raw,
                    work_mode_raw=workplace,
                    description_html="\n".join(html_parts),
                    job_url=(item.get("hostedUrl") or board_url).strip(),
                    posted_at=_to_iso_utc(item.get("createdAt")),
                    salary_min=sal_min,
                    salary_max=sal_max,
                    salary_currency=sal_cur,
                    salary_period=sal_period,
                    raw_compensation_text=raw_sal_desc,
                )
            )
        truncated, reason = _resolve_coverage_meta(len(raw_jobs), total_on_board, max_jobs)
        return ATSBoardResult(
            "lever",
            slug,
            board_url,
            jobs=raw_jobs,
            total_jobs_on_board=total_on_board,
            found=True,
            truncated=truncated,
            coverage_reason=reason,
        )
    except Exception as exc:
        return ATSBoardResult("lever", slug, board_url, found=False, coverage_reason="not_found", error=str(exc))


async def _fetch_workable(
    session: AsyncSession,
    slug: str,
    timeout: float,
    max_jobs: int,
    telemetry: Optional[RequestTelemetry],
    retries: int,
) -> ATSBoardResult:
    board_url = _build_board_url("workable", slug)
    api_url = f"https://apply.workable.com/api/v1/widget/accounts/{slug}?details=true"
    try:
        resp = await http_get_with_telemetry(
            session, api_url, timeout=timeout, telemetry=telemetry, retries=retries
        )
        if resp is None or resp.status_code != 200:
            return ATSBoardResult("workable", slug, board_url, found=False, coverage_reason="not_found")
        data = resp.json()
        if not isinstance(data, dict) or "jobs" not in data:
            return ATSBoardResult("workable", slug, board_url, found=False, coverage_reason="not_found")

        all_items = data.get("jobs") or []
        total_on_board = len(all_items)

        # Покинуті/тестові акаунти Workable повертають 200 OK і jobs: [] — не видаємо їх за активний ATS
        if total_on_board == 0:
            return ATSBoardResult("workable", slug, board_url, found=False, coverage_reason="not_found")

        company_name = (data.get("name") or "").strip()
        lim = _slice_limit(max_jobs)

        raw_jobs: List[RawJob] = []
        for item in all_items[:lim]:
            if not isinstance(item, dict):
                continue
            loc_parts = [p for p in (item.get("city"), item.get("state"), item.get("country")) if p]
            work_mode = "Remote" if item.get("telecommuting") is True else ""
            desc_parts = [
                item.get("description") or "",
                item.get("requirements") or "",
                item.get("benefits") or "",
            ]
            raw_jobs.append(
                RawJob(
                    job_id=str(item.get("shortcode", "")),
                    title=(item.get("title") or "").strip(),
                    department_raw=(item.get("department") or "").strip(),
                    location_raw=", ".join(loc_parts),
                    work_mode_raw=work_mode,
                    description_html="\n".join(desc_parts),
                    job_url=(item.get("url") or board_url).strip(),
                    posted_at=_to_iso_utc(item.get("published_on")),
                )
            )
        truncated, reason = _resolve_coverage_meta(len(raw_jobs), total_on_board, max_jobs)
        return ATSBoardResult(
            "workable",
            slug,
            board_url,
            company_name=company_name,
            jobs=raw_jobs,
            total_jobs_on_board=total_on_board,
            found=True,
            truncated=truncated,
            coverage_reason=reason,
        )
    except Exception as exc:
        return ATSBoardResult("workable", slug, board_url, found=False, coverage_reason="not_found", error=str(exc))


async def _fetch_smartrecruiters_detail(
    session: AsyncSession,
    slug: str,
    posting_id: str,
    timeout: float,
    sem: asyncio.Semaphore,
    telemetry: Optional[RequestTelemetry],
) -> str:
    url = f"https://api.smartrecruiters.com/v1/companies/{slug}/postings/{posting_id}"
    async with sem:
        try:
            resp = await http_get_with_telemetry(
                session, url, timeout=timeout, telemetry=telemetry, retries=0
            )
            if resp is None or resp.status_code != 200:
                return ""
            detail = resp.json()
            sections = (detail.get("jobAd") or {}).get("sections") or {}
            parts = []
            for key in ("companyDescription", "jobDescription", "qualifications", "additionalInformation"):
                sec = sections.get(key)
                if isinstance(sec, dict) and sec.get("text"):
                    parts.append(str(sec["text"]))
            return "\n".join(parts)
        except Exception:
            return ""


async def _fetch_smartrecruiters(
    session: AsyncSession,
    slug: str,
    timeout: float,
    max_jobs: int,
    telemetry: Optional[RequestTelemetry],
    retries: int,
    fetch_details: bool = True,
) -> ATSBoardResult:
    board_url = _build_board_url("smartrecruiters", slug)
    target_cap = max_jobs if max_jobs > 0 else 1000
    page_size = min(target_cap, 100)

    try:
        items: List[Dict[str, Any]] = []
        total_on_board = 0
        offset = 0

        # Пагінація по 100 записів (у probe_mode беремо лише першу сторінку для швидкості)
        max_pages = 1 if not fetch_details else max(1, (target_cap + 99) // 100)
        for _ in range(max_pages):
            api_url = f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit={page_size}&offset={offset}"
            resp = await http_get_with_telemetry(
                session, api_url, timeout=timeout, telemetry=telemetry, retries=retries
            )
            if resp is None or resp.status_code != 200:
                if offset == 0:
                    return ATSBoardResult("smartrecruiters", slug, board_url, found=False, coverage_reason="not_found")
                break
            data = resp.json()
            if not isinstance(data, dict) or "content" not in data:
                if offset == 0:
                    return ATSBoardResult("smartrecruiters", slug, board_url, found=False, coverage_reason="not_found")
                break

            content_list = [x for x in (data.get("content") or []) if isinstance(x, dict)]
            if offset == 0:
                total_on_board = int(data.get("totalFound") or len(content_list))
            if not content_list:
                break

            items.extend(content_list)
            offset += len(content_list)
            if len(items) >= target_cap or offset >= total_on_board:
                break

        # SmartRecruiters повертає 200 OK і totalFound=0 для будь-якого неіснуючого слага
        if total_on_board == 0 and not items:
            return ATSBoardResult("smartrecruiters", slug, board_url, found=False, coverage_reason="not_found")

        items = items[:target_cap]
        company_name = ""
        if items:
            company_name = ((items[0].get("company") or {}).get("name") or "").strip()

        detail_map: Dict[str, str] = {}
        if fetch_details and items:
            detail_sem = asyncio.Semaphore(10)
            detail_items = items[:60]
            detail_texts = await asyncio.gather(
                *[
                    _fetch_smartrecruiters_detail(
                        session, slug, str(it.get("id", "")), DEFAULT_HTTP_TIMEOUT, detail_sem, telemetry
                    )
                    for it in detail_items
                    if it.get("id")
                ]
            )
            for it, txt in zip([x for x in detail_items if x.get("id")], detail_texts):
                detail_map[str(it["id"])] = txt

        raw_jobs: List[RawJob] = []
        for item in items:
            jid = str(item.get("id", ""))
            loc = item.get("location") or {}
            loc_parts = [p for p in (loc.get("city"), loc.get("region"), loc.get("country")) if p]
            work_mode = ""
            if loc.get("remote") is True:
                work_mode = "Remote"
            elif loc.get("hybrid") is True:
                work_mode = "Hybrid"
            dept = ((item.get("department") or {}).get("label") or "").strip()
            job_url = f"https://jobs.smartrecruiters.com/{slug}/{jid}" if jid else board_url

            raw_jobs.append(
                RawJob(
                    job_id=jid,
                    title=(item.get("name") or "").strip(),
                    department_raw=dept,
                    location_raw=", ".join(loc_parts),
                    work_mode_raw=work_mode,
                    description_html=detail_map.get(jid, ""),
                    job_url=job_url,
                    posted_at=_to_iso_utc(item.get("releasedDate")),
                )
            )
        truncated, reason = _resolve_coverage_meta(len(raw_jobs), total_on_board, max_jobs)
        return ATSBoardResult(
            "smartrecruiters",
            slug,
            board_url,
            company_name=company_name,
            jobs=raw_jobs,
            total_jobs_on_board=total_on_board,
            found=True,
            truncated=truncated,
            coverage_reason=reason,
        )
    except Exception as exc:
        return ATSBoardResult("smartrecruiters", slug, board_url, found=False, coverage_reason="not_found", error=str(exc))


async def _fetch_recruitee(
    session: AsyncSession,
    slug: str,
    timeout: float,
    max_jobs: int,
    telemetry: Optional[RequestTelemetry],
    retries: int,
) -> ATSBoardResult:
    board_url = _build_board_url("recruitee", slug)
    api_url = f"https://{slug}.recruitee.com/api/offers/"
    try:
        resp = await http_get_with_telemetry(
            session, api_url, timeout=timeout, telemetry=telemetry, retries=retries
        )
        if resp is None or resp.status_code != 200:
            return ATSBoardResult("recruitee", slug, board_url, found=False, coverage_reason="not_found")
        data = resp.json()
        if not isinstance(data, dict) or "offers" not in data:
            return ATSBoardResult("recruitee", slug, board_url, found=False, coverage_reason="not_found")

        all_offers = [
            o
            for o in (data.get("offers") or [])
            if isinstance(o, dict)
            and (not o.get("status") or str(o.get("status")).lower() in {"published", "open"})
        ]
        total_on_board = len(all_offers)
        lim = _slice_limit(max_jobs)
        raw_jobs: List[RawJob] = []
        company_name = ""
        for item in all_offers[:lim]:
            if not company_name and item.get("company_name"):
                company_name = str(item.get("company_name")).strip()
            work_mode = ""
            if item.get("remote") is True:
                work_mode = "Remote"
            elif item.get("hybrid") is True:
                work_mode = "Hybrid"
            desc_parts = [
                item.get("description") or "",
                item.get("requirements") or "",
                item.get("benefits") or "",
            ]
            sal_obj = item.get("salary")
            sal_min = _safe_float(item.get("min_salary"))
            sal_max = _safe_float(item.get("max_salary"))
            sal_cur = (item.get("salary_currency") or "").upper() or None
            sal_period_raw = str(item.get("salary_period") or "").lower()
            raw_comp_text = ""

            if isinstance(sal_obj, dict):
                sal_min = sal_min or _safe_float(sal_obj.get("min"))
                sal_max = sal_max or _safe_float(sal_obj.get("max"))
                sal_cur = sal_cur or ((sal_obj.get("currency") or "").upper() or None)
                sal_period_raw = sal_period_raw or str(sal_obj.get("period") or "").lower()
            elif isinstance(sal_obj, str):
                raw_comp_text = sal_obj.strip()

            sal_period = None
            if sal_min or sal_max:
                if "hour" in sal_period_raw:
                    sal_period = "hourly"
                elif "month" in sal_period_raw:
                    sal_period = "monthly"
                else:
                    sal_period = "yearly"

            raw_jobs.append(
                RawJob(
                    job_id=str(item.get("id", "")),
                    title=(item.get("title") or "").strip(),
                    department_raw=(item.get("department") or "").strip(),
                    location_raw=(item.get("location") or "").strip(),
                    work_mode_raw=work_mode,
                    description_html="\n".join(desc_parts),
                    job_url=(item.get("careers_url") or board_url).strip(),
                    posted_at=_to_iso_utc(item.get("published_at") or item.get("created_at")),
                    salary_min=sal_min,
                    salary_max=sal_max,
                    salary_currency=sal_cur,
                    salary_period=sal_period,
                    raw_compensation_text=raw_comp_text,
                )
            )
        truncated, reason = _resolve_coverage_meta(len(raw_jobs), total_on_board, max_jobs)
        return ATSBoardResult(
            "recruitee",
            slug,
            board_url,
            company_name=company_name,
            jobs=raw_jobs,
            total_jobs_on_board=total_on_board,
            found=True,
            truncated=truncated,
            coverage_reason=reason,
        )
    except Exception as exc:
        return ATSBoardResult("recruitee", slug, board_url, found=False, coverage_reason="not_found", error=str(exc))


def _parse_personio_xml(
    text: str,
    slug: str,
    board_url: str,
    max_jobs: int,
) -> Tuple[int, List[RawJob], int]:
    """Парсить XML-фід Personio. Повертає (total_on_board, raw_jobs, jobs_with_description)."""
    root = ET.fromstring(text)
    all_positions = root.findall("position")
    total_on_board = len(all_positions)
    lim = _slice_limit(max_jobs)

    raw_jobs: List[RawJob] = []
    with_desc = 0
    for pos in all_positions[:lim]:
        jid = (pos.findtext("id") or "").strip()
        title = (pos.findtext("name") or "").strip()
        dept = (pos.findtext("department") or "").strip()
        office = (pos.findtext("office") or "").strip()
        created = _to_iso_utc(pos.findtext("createdAt"))

        desc_parts: List[str] = []
        for jd in pos.findall("./jobDescriptions/jobDescription"):
            jd_name = html.unescape((jd.findtext("name") or "").strip())
            jd_val = html.unescape((jd.findtext("value") or "").strip())
            if jd_name:
                desc_parts.append(f"<h3>{jd_name}</h3>")
            if jd_val:
                desc_parts.append(jd_val)

        desc_html = "\n".join(desc_parts)
        if desc_html.strip():
            with_desc += 1

        job_url = f"https://{slug}.jobs.personio.de/job/{jid}" if jid else board_url
        raw_jobs.append(
            RawJob(
                job_id=jid,
                title=title,
                department_raw=dept,
                location_raw=office,
                description_html=desc_html,
                job_url=job_url,
                posted_at=created,
            )
        )
    return (total_on_board, raw_jobs, with_desc)


async def _fetch_personio(
    session: AsyncSession,
    slug: str,
    timeout: float,
    max_jobs: int,
    telemetry: Optional[RequestTelemetry],
    retries: int,
) -> ATSBoardResult:
    board_url = _build_board_url("personio", slug)
    candidate_urls = (
        f"https://{slug}.jobs.personio.de/xml?language=en",
        f"https://{slug}.jobs.personio.de/xml",
    )
    best_result: Optional[ATSBoardResult] = None
    best_desc_count = -1

    try:
        for api_url in candidate_urls:
            resp = await http_get_with_telemetry(
                session, api_url, timeout=timeout, telemetry=telemetry, retries=retries
            )
            if resp is None or resp.status_code != 200:
                continue
            text = resp.text or ""
            if "<workzag-jobs" not in text:
                continue

            total_on_board, raw_jobs, with_desc = _parse_personio_xml(
                text, slug, board_url, max_jobs
            )
            truncated, reason = _resolve_coverage_meta(len(raw_jobs), total_on_board, max_jobs)
            candidate = ATSBoardResult(
                "personio",
                slug,
                board_url,
                jobs=raw_jobs,
                total_jobs_on_board=total_on_board,
                found=True,
                truncated=truncated,
                coverage_reason=reason,
            )
            if with_desc > best_desc_count:
                best_result = candidate
                best_desc_count = with_desc
            if with_desc > 0:
                break

        if best_result is not None:
            return best_result
        return ATSBoardResult("personio", slug, board_url, found=False, coverage_reason="not_found")
    except Exception as exc:
        return ATSBoardResult("personio", slug, board_url, found=False, coverage_reason="not_found", error=str(exc))


async def fetch_ats_board(
    session: AsyncSession,
    provider: str,
    slug: str,
    *,
    max_jobs: int = 150,
    probe_mode: bool = False,
    telemetry: Optional[RequestTelemetry] = None,
) -> ATSBoardResult:
    """Уніфікований клієнт для отримання вакансій із будь-якого з 7 підтримуваних ATS."""
    timeout = ATS_PROBE_TIMEOUT if probe_mode else DEFAULT_HTTP_TIMEOUT
    retries = 0 if probe_mode else 1
    provider_clean = provider.strip().lower()
    slug_clean = slug.strip().strip("/")

    if provider_clean == "greenhouse":
        return await _fetch_greenhouse(session, slug_clean, timeout, max_jobs, telemetry, retries)
    if provider_clean == "ashby":
        return await _fetch_ashby(session, slug_clean, timeout, max_jobs, telemetry, retries)
    if provider_clean == "lever":
        return await _fetch_lever(session, slug_clean, timeout, max_jobs, telemetry, retries)
    if provider_clean == "workable":
        return await _fetch_workable(session, slug_clean, timeout, max_jobs, telemetry, retries)
    if provider_clean == "smartrecruiters":
        return await _fetch_smartrecruiters(
            session, slug_clean, timeout, max_jobs, telemetry, retries, fetch_details=not probe_mode
        )
    if provider_clean == "recruitee":
        return await _fetch_recruitee(session, slug_clean, timeout, max_jobs, telemetry, retries)
    if provider_clean == "personio":
        return await _fetch_personio(session, slug_clean, timeout, max_jobs, telemetry, retries)

    return ATSBoardResult(
        provider=provider_clean,
        slug=slug_clean,
        board_url="",
        found=False,
        coverage_reason="not_found",
        error=f"Unsupported ATS provider: {provider}",
    )
