import asyncio
import os
from collections import Counter
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from aiohttp import web
from apify import Actor
from curl_cffi.requests import AsyncSession

from .ats_discovery import (
    derive_company_name_from_domain,
    discover_and_fetch_ats,
    normalize_domain,
    parse_ats_url,
)
from .jd_analyzer import AnalyzedJob, analyze_job, is_posted_within_days
from .schemas import build_company_record, build_job_record


def _filter_analyzed_jobs(
    jobs: Sequence[AnalyzedJob],
    *,
    department_filter: Sequence[str],
    tech_keywords_filter: Sequence[str],
    posted_within_days: int,
) -> List[AnalyzedJob]:
    """Фільтрує проаналізовані вакансії за датою, відділами та ключовими технологіями."""
    dept_norm = {d.strip().lower() for d in department_filter if d and d.strip() and d.strip().lower() != "all"}
    tech_norm = {t.strip().lower() for t in tech_keywords_filter if t and t.strip()}

    matched: List[AnalyzedJob] = []
    for job in jobs:
        if posted_within_days > 0 and not is_posted_within_days(job.posted_dt, posted_within_days):
            continue

        if dept_norm and job.department.lower() not in dept_norm:
            continue

        if tech_norm:
            job_techs_lower = {t.lower() for t in job.mentioned_technologies}
            text_lower = job.clean_text.lower()
            has_any_tech = any(
                (kw in job_techs_lower) or (kw in text_lower)
                for kw in tech_norm
            )
            if not has_any_tech:
                continue

        matched.append(job)

    return matched


async def _process_target(
    session: AsyncSession,
    *,
    domain: Optional[str],
    ats_url: Optional[str],
    output_mode: str,
    department_filter: Sequence[str],
    tech_keywords_filter: Sequence[str],
    posted_within_days: int,
    max_jobs_per_company: int,
    include_full_description: bool,
    proxy_url: Optional[str],
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """
    Обробляє одну компанію (домен або прямий ATS URL).
    Повертає (records_for_dataset, company_summary_meta).
    """
    clean_domain = normalize_domain(domain or "")
    board = await discover_and_fetch_ats(
        session,
        domain=clean_domain or None,
        ats_url=ats_url,
        max_jobs=max_jobs_per_company,
        proxy_url=proxy_url,
    )

    # Визначаємо назву компанії
    if board.company_name:
        company_name = board.company_name
    elif clean_domain:
        company_name = derive_company_name_from_domain(clean_domain)
    elif board.slug:
        company_name = board.slug.replace("-", " ").replace("_", " ").title()
    else:
        company_name = "Unknown"

    display_domain = clean_domain or (f"{board.slug} ({board.provider})" if board.slug else (ats_url or ""))

    if not board.found:
        status = "error" if board.error else "no_ats_found"
        if output_mode == "per_company":
            rec = build_company_record(
                domain=display_domain,
                company_name=company_name,
                board=board,
                all_analyzed_jobs=[],
                matched_jobs=[],
                scan_status=status,
                error=board.error,
            )
            return ([rec], {"status": status, "provider": "none", "jobs": 0, "techs": []})
        return ([], {"status": status, "provider": "none", "jobs": 0, "techs": []})

    all_analyzed = [
        analyze_job(raw_job, company_name=company_name, domain=clean_domain or board.slug)
        for raw_job in board.jobs
    ]
    matched = _filter_analyzed_jobs(
        all_analyzed,
        department_filter=department_filter,
        tech_keywords_filter=tech_keywords_filter,
        posted_within_days=posted_within_days,
    )

    if not all_analyzed:
        status = "no_open_jobs"
    elif not matched:
        status = "no_matching_jobs"
    else:
        status = "success"

    all_techs = sorted({t for j in matched for t in j.mentioned_technologies})

    if output_mode == "per_job":
        records = [
            build_job_record(
                domain=display_domain,
                company_name=company_name,
                board=board,
                job=job,
                include_full_description=include_full_description,
            )
            for job in matched
        ]
        return (
            records,
            {
                "status": status,
                "provider": board.provider,
                "jobs": len(records),
                "techs": all_techs,
            },
        )

    company_record = build_company_record(
        domain=display_domain,
        company_name=company_name,
        board=board,
        all_analyzed_jobs=all_analyzed,
        matched_jobs=matched,
        scan_status=status,
        error=board.error,
    )
    return (
        [company_record],
        {
            "status": status,
            "provider": board.provider,
            "jobs": max(board.total_jobs_on_board, len(all_analyzed)),
            "techs": all_techs,
        },
    )


def _build_summary_markdown(
    *,
    total_targets: int,
    output_mode: str,
    total_dataset_items: int,
    status_counts: Counter[str],
    provider_counts: Counter[str],
    tech_counts: Counter[str],
) -> str:
    lines = [
        "# ATS Hiring Signals & JD Tech-Stack Extractor — Run Summary",
        "",
        f"- **Targets processed:** {total_targets}",
        f"- **Output mode:** `{output_mode}`",
        f"- **Total dataset rows pushed:** {total_dataset_items}",
        "",
        "## Scan Status Breakdown",
    ]
    for status, count in status_counts.most_common():
        lines.append(f"- `{status}`: **{count}**")

    lines.append("")
    lines.append("## Detected ATS Providers")
    if provider_counts:
        for provider, count in provider_counts.most_common():
            lines.append(f"- `{provider}`: **{count}**")
    else:
        lines.append("- None detected")

    lines.append("")
    lines.append("## Top 15 Technologies Found in Job Descriptions")
    if tech_counts:
        for tech, count in tech_counts.most_common(15):
            lines.append(f"- **{tech}**: {count} companies")
    else:
        lines.append("- No technologies detected")

    return "\n".join(lines) + "\n"


async def _run_standby_server() -> None:
    """HTTP-сервер для Apify Standby Mode (миттєві запити з Clay / n8n)."""
    port = int(os.environ.get("ACTOR_STANDBY_PORT", os.environ.get("APIFY_CONTAINER_PORT", "4321")))

    async def handle_root(request: web.Request) -> web.Response:
        if request.headers.get("x-apify-container-server-readiness-probe"):
            return web.Response(text="OK", status=200)
        return web.json_response(
            {
                "status": "ready",
                "actor": "ats-hiring-tech-stack-extractor",
                "usage": "GET /jobs?domain=linear.app&outputMode=per_company",
            }
        )

    async def handle_jobs(request: web.Request) -> web.Response:
        domain = request.query.get("domain", "").strip()
        ats_url = request.query.get("atsUrl", "").strip()
        if not domain and not ats_url:
            return web.json_response(
                {"error": "Provide 'domain' or 'atsUrl' query parameter."},
                status=400,
            )

        output_mode = request.query.get("outputMode", "per_company").strip().lower()
        if output_mode not in {"per_company", "per_job"}:
            output_mode = "per_company"

        dept_raw = request.query.get("departmentFilter", "")
        dept_filter = [x.strip() for x in dept_raw.split(",") if x.strip()]

        tech_raw = request.query.get("techKeywordsFilter", "")
        tech_filter = [x.strip() for x in tech_raw.split(",") if x.strip()]

        try:
            posted_days = max(0, int(request.query.get("postedWithinDays", "0")))
        except ValueError:
            posted_days = 0

        try:
            max_jobs = max(1, min(500, int(request.query.get("maxJobsPerCompany", "150"))))
        except ValueError:
            max_jobs = 150

        include_full = request.query.get("includeFullDescription", "false").lower() == "true"

        async with AsyncSession(impersonate="chrome") as session:
            records, _ = await _process_target(
                session,
                domain=domain or None,
                ats_url=ats_url or None,
                output_mode=output_mode,
                department_filter=dept_filter,
                tech_keywords_filter=tech_filter,
                posted_within_days=posted_days,
                max_jobs_per_company=max_jobs,
                include_full_description=include_full,
                proxy_url=None,
            )

        return web.json_response({"count": len(records), "items": records})

    app = web.Application()
    app.router.add_get("/", handle_root)
    app.router.add_get("/jobs", handle_jobs)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    Actor.log.info(f"Standby HTTP server listening on port {port}")

    try:
        while True:
            await asyncio.sleep(3600)
    finally:
        await runner.cleanup()


async def main() -> None:
    async with Actor:
        if os.environ.get("APIFY_META_ORIGIN") == "STANDBY":
            await _run_standby_server()
            return

        actor_input: Dict[str, Any] = await Actor.get_input() or {}

        raw_domains: List[str] = actor_input.get("domains") or []
        raw_ats_urls: List[str] = actor_input.get("atsUrls") or []
        output_mode: str = str(actor_input.get("outputMode") or "per_company").strip().lower()
        if output_mode not in {"per_company", "per_job"}:
            output_mode = "per_company"

        department_filter: List[str] = actor_input.get("departmentFilter") or []
        tech_keywords_filter: List[str] = actor_input.get("techKeywordsFilter") or []
        posted_within_days: int = max(0, int(actor_input.get("postedWithinDays") or 0))
        max_jobs_per_company: int = max(1, min(1000, int(actor_input.get("maxJobsPerCompany") or 150)))
        include_full_description: bool = bool(actor_input.get("includeFullDescription") or False)
        max_concurrency: int = max(1, min(30, int(actor_input.get("maxConcurrency") or 15)))
        proxy_input: Dict[str, Any] = actor_input.get("proxyConfiguration") or {}

        # Формуємо дедуплікований список цілей: (domain, ats_url)
        targets: List[Tuple[Optional[str], Optional[str]]] = []
        seen_keys: Set[str] = set()

        for u in raw_ats_urls:
            u_clean = (u or "").strip()
            if not u_clean:
                continue
            parsed = parse_ats_url(u_clean)
            dedup_key = f"ats:{parsed[0]}:{parsed[1].lower()}" if parsed else f"ats_raw:{u_clean.lower()}"
            if dedup_key not in seen_keys:
                seen_keys.add(dedup_key)
                targets.append((None, u_clean))

        for d in raw_domains:
            norm = normalize_domain(d)
            if not norm:
                continue
            dedup_key = f"dom:{norm}"
            if dedup_key not in seen_keys:
                seen_keys.add(dedup_key)
                targets.append((norm, None))

        if not targets:
            Actor.log.warning("No valid domains or ATS URLs provided in input.")
            return

        Actor.log.info(
            f"Starting ATS extraction for {len(targets)} targets "
            f"(outputMode={output_mode}, maxConcurrency={max_concurrency})."
        )

        # Опціональний проксі (використовується лише для fallback-перевірки /careers)
        proxy_config = None
        if proxy_input.get("useApifyProxy") or proxy_input.get("proxyUrls"):
            proxy_config = await Actor.create_proxy_configuration(actor_proxy_input=proxy_input)

        semaphore = asyncio.Semaphore(max_concurrency)
        status_counts: Counter[str] = Counter()
        provider_counts: Counter[str] = Counter()
        tech_counts: Counter[str] = Counter()
        total_pushed = 0

        async with AsyncSession(impersonate="chrome") as session:

            async def worker(dom: Optional[str], ats_u: Optional[str]) -> None:
                nonlocal total_pushed
                async with semaphore:
                    p_url = await proxy_config.new_url() if proxy_config else None
                    try:
                        records, meta = await _process_target(
                            session,
                            domain=dom,
                            ats_url=ats_u,
                            output_mode=output_mode,
                            department_filter=department_filter,
                            tech_keywords_filter=tech_keywords_filter,
                            posted_within_days=posted_within_days,
                            max_jobs_per_company=max_jobs_per_company,
                            include_full_description=include_full_description,
                            proxy_url=p_url,
                        )
                        status_counts[meta["status"]] += 1
                        if meta["provider"] and meta["provider"] != "none":
                            provider_counts[meta["provider"]] += 1
                        for t in meta["techs"]:
                            tech_counts[t] += 1

                        if records:
                            await Actor.push_data(records)
                            total_pushed += len(records)

                        Actor.log.info(
                            f"[{dom or ats_u}] status={meta['status']} "
                            f"ats={meta['provider']} jobs={meta['jobs']} techs={len(meta['techs'])}"
                        )
                    except Exception as exc:
                        status_counts["error"] += 1
                        Actor.log.error(f"[{dom or ats_u}] Unexpected error: {exc}")

            await asyncio.gather(*(worker(dom, ats_u) for dom, ats_u in targets))

        summary_md = _build_summary_markdown(
            total_targets=len(targets),
            output_mode=output_mode,
            total_dataset_items=total_pushed,
            status_counts=status_counts,
            provider_counts=provider_counts,
            tech_counts=tech_counts,
        )
        await Actor.set_value("SUMMARY.md", summary_md, content_type="text/markdown")
        Actor.log.info(f"Finished! Pushed {total_pushed} items to dataset.")
