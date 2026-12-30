import asyncio
import os
import time
from collections import Counter
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from aiohttp import web
from apify import Actor
from curl_cffi.requests import AsyncSession

from .ats_clients import ATSBoardResult, RawJob, RequestTelemetry
from .ats_discovery import (
    derive_company_name_from_domain,
    discover_and_fetch_ats,
    normalize_domain,
    parse_ats_url,
)
from .jd_analyzer import AnalyzedJob, analyze_job, is_posted_within_days
from .schemas import build_company_record, build_job_record

EVENT_COMPANY_ENRICHED = "company-enriched"
EVENT_JOB_EXTRACTED = "job-extracted"
TARGET_TIMEOUT_SECONDS: float = 90.0


async def _safe_charge(event_name: str, count: int = 1) -> Tuple[int, bool]:
    if count <= 0:
        return (0, False)
    try:
        result = await Actor.charge(event_name=event_name, count=count)
        charged = int(getattr(result, "charged_count", count) or 0)
        limit_reached = bool(getattr(result, "event_charge_limit_reached", False))
        return (charged, limit_reached)
    except Exception as exc:
        Actor.log.debug(f"Actor.charge skipped for '{event_name}': {exc}")
        return (0, False)


def _deduplicate_raw_jobs(jobs: Sequence[RawJob]) -> List[RawJob]:
    unique: List[RawJob] = []
    seen: Set[str] = set()
    for job in jobs:
        key = (job.job_id or "").strip() or (job.job_url or "").strip() or f"{job.title}|{job.location_raw}"
        if key in seen:
            continue
        seen.add(key)
        unique.append(job)
    return unique


def _filter_analyzed_jobs(
    jobs: Sequence[AnalyzedJob],
    *,
    department_filter: Sequence[str],
    tech_keywords_filter: Sequence[str],
    posted_within_days: int,
) -> List[AnalyzedJob]:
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
    telemetry: Optional[RequestTelemetry] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    clean_domain = normalize_domain(domain or "")
    board = await discover_and_fetch_ats(
        session,
        domain=clean_domain or None,
        ats_url=ats_url,
        max_jobs=max_jobs_per_company,
        proxy_url=proxy_url,
        telemetry=telemetry,
    )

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
        meta = {
            "status": status,
            "provider": "none",
            "discovery_method": board.discovery_method or "not_found",
            "jobs": 0,
            "techs": [],
            "billable": False,
            "error": board.error,
        }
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
            return ([rec], meta)
        return ([], meta)

    unique_raw_jobs = _deduplicate_raw_jobs(board.jobs)
    all_analyzed: List[AnalyzedJob] = []
    target_domain_token = clean_domain or board.slug
    for idx, raw_job in enumerate(unique_raw_jobs):
        all_analyzed.append(
            analyze_job(raw_job, company_name=company_name, domain=target_domain_token)
        )
        if (idx + 1) % 10 == 0:
            await asyncio.sleep(0)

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
                "discovery_method": board.discovery_method,
                "jobs": len(records),
                "techs": all_techs,
                "billable": len(records) > 0,
                "error": board.error,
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
            "discovery_method": board.discovery_method,
            "jobs": max(board.total_jobs_on_board, len(all_analyzed)),
            "techs": all_techs,
            "billable": len(all_analyzed) > 0,
            "error": board.error,
        },
    )


def _build_summary_markdown(
    *,
    total_targets: int,
    output_mode: str,
    total_dataset_items: int,
    duration_sec: float,
    status_counts: Counter[str],
    provider_counts: Counter[str],
    discovery_counts: Counter[str],
    tech_counts: Counter[str],
    charged_events: Counter[str],
    telemetry: RequestTelemetry,
    unprocessed_targets: List[Dict[str, Any]],
) -> str:
    lines = [
        "# ATS Hiring Signals & JD Tech-Stack Extractor — Run Summary",
        "",
        f"- **Targets processed:** {total_targets}",
        f"- **Output mode:** `{output_mode}`",
        f"- **Total dataset rows pushed:** {total_dataset_items}",
        f"- **Duration:** {duration_sec:.1f}s",
        "",
        "## HTTP Telemetry",
        f"- **Total HTTP requests:** {telemetry.requests_total}",
        f"- **Retries:** {telemetry.retries_total}",
        f"- **Failed requests:** {telemetry.failed_total}",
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
    lines.append("## ATS Discovery Methods")
    if discovery_counts:
        for method, count in discovery_counts.most_common():
            lines.append(f"- `{method}`: **{count}**")
    else:
        lines.append("- None")

    if unprocessed_targets:
        lines.append("")
        lines.append("## Unprocessed / Empty Targets")
        for item in unprocessed_targets:
            lines.append(f"- `{item['target']}` → `{item['status']}` ({item['reason']})")

    if charged_events:
        lines.append("")
        lines.append("## Billable Events (Pay-per-Event)")
        for ev, count in charged_events.most_common():
            lines.append(f"- `{ev}`: **{count}**")

    lines.append("")
    lines.append("## Top 15 Technologies Found in Job Descriptions")
    if tech_counts:
        for tech, count in tech_counts.most_common(15):
            lines.append(f"- **{tech}**: {count} companies")
    else:
        lines.append("- No technologies detected")

    return "\n".join(lines) + "\n"


async def _run_standby_server() -> None:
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
            max_jobs = max(0, min(2000, int(request.query.get("maxJobsPerCompany", "150"))))
        except ValueError:
            max_jobs = 150

        include_full = request.query.get("includeFullDescription", "false").lower() == "true"
        telemetry = RequestTelemetry()

        async with AsyncSession(impersonate="chrome") as session:
            try:
                records, meta = await asyncio.wait_for(
                    _process_target(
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
                        telemetry=telemetry,
                    ),
                    timeout=TARGET_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                return web.json_response(
                    {"error": f"Target timed out after {int(TARGET_TIMEOUT_SECONDS)}s"},
                    status=504,
                )

        if meta.get("billable") and records:
            if output_mode == "per_company":
                await _safe_charge(EVENT_COMPANY_ENRICHED, 1)
            else:
                await _safe_charge(EVENT_JOB_EXTRACTED, len(records))

        return web.json_response(
            {"count": len(records), "telemetry": telemetry.to_dict(), "items": records}
        )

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

        started_ts = time.monotonic()
        actor_input: Dict[str, Any] = await Actor.get_input() or {}

        raw_domains: List[str] = actor_input.get("domains") or []
        raw_ats_urls: List[str] = actor_input.get("atsUrls") or []
        output_mode: str = str(actor_input.get("outputMode") or "per_company").strip().lower()
        if output_mode not in {"per_company", "per_job"}:
            output_mode = "per_company"

        department_filter: List[str] = actor_input.get("departmentFilter") or []
        tech_keywords_filter: List[str] = actor_input.get("techKeywordsFilter") or []
        posted_within_days: int = max(0, int(actor_input.get("postedWithinDays") or 0))

        # maxJobsPerCompany = 0 означає повний збір без обмеження (дефолт: 150)
        raw_max_jobs = actor_input.get("maxJobsPerCompany")
        if raw_max_jobs is None:
            max_jobs_per_company = 150
        else:
            max_jobs_per_company = max(0, min(5000, int(raw_max_jobs)))

        include_full_description: bool = bool(actor_input.get("includeFullDescription") or False)
        max_concurrency: int = max(1, min(8, int(actor_input.get("maxConcurrency") or 6)))
        proxy_input: Dict[str, Any] = actor_input.get("proxyConfiguration") or {}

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
            f"(outputMode={output_mode}, maxJobsPerCompany={max_jobs_per_company}, "
            f"maxConcurrency={max_concurrency}, targetTimeout={int(TARGET_TIMEOUT_SECONDS)}s)."
        )

        proxy_config = None
        if proxy_input.get("useApifyProxy") or proxy_input.get("proxyUrls"):
            proxy_config = await Actor.create_proxy_configuration(actor_proxy_input=proxy_input)

        semaphore = asyncio.Semaphore(max_concurrency)
        telemetry = RequestTelemetry()
        status_counts: Counter[str] = Counter()
        provider_counts: Counter[str] = Counter()
        discovery_counts: Counter[str] = Counter()
        tech_counts: Counter[str] = Counter()
        charged_events: Counter[str] = Counter()
        unprocessed_targets: List[Dict[str, Any]] = []
        total_pushed = 0
        budget_exhausted = False

        async with AsyncSession(impersonate="chrome") as session:

            async def worker(dom: Optional[str], ats_u: Optional[str]) -> None:
                nonlocal total_pushed, budget_exhausted
                async with semaphore:
                    if budget_exhausted:
                        return
                    p_url = await proxy_config.new_url() if proxy_config else None
                    target_label = dom or ats_u or "unknown"
                    try:
                        records, meta = await asyncio.wait_for(
                            _process_target(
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
                                telemetry=telemetry,
                            ),
                            timeout=TARGET_TIMEOUT_SECONDS,
                        )
                        status_counts[meta["status"]] += 1
                        if meta["provider"] and meta["provider"] != "none":
                            provider_counts[meta["provider"]] += 1
                        if meta.get("discovery_method"):
                            discovery_counts[meta["discovery_method"]] += 1
                        for t in meta["techs"]:
                            tech_counts[t] += 1

                        if meta["status"] != "success":
                            unprocessed_targets.append(
                                {
                                    "target": target_label,
                                    "status": meta["status"],
                                    "ats_provider": meta["provider"],
                                    "reason": meta.get("error") or meta["status"],
                                }
                            )

                        if records:
                            await Actor.push_data(records)
                            total_pushed += len(records)

                            if meta.get("billable"):
                                if output_mode == "per_company":
                                    charged, limit_hit = await _safe_charge(EVENT_COMPANY_ENRICHED, 1)
                                    if charged:
                                        charged_events[EVENT_COMPANY_ENRICHED] += charged
                                    if limit_hit:
                                        budget_exhausted = True
                                else:
                                    charged, limit_hit = await _safe_charge(EVENT_JOB_EXTRACTED, len(records))
                                    if charged:
                                        charged_events[EVENT_JOB_EXTRACTED] += charged
                                    if limit_hit:
                                        budget_exhausted = True

                        Actor.log.info(
                            f"[{target_label}] status={meta['status']} "
                            f"ats={meta['provider']} via={meta.get('discovery_method')} "
                            f"jobs={meta['jobs']} techs={len(meta['techs'])}"
                        )
                    except asyncio.TimeoutError:
                        status_counts["timeout"] += 1
                        discovery_counts["timeout"] += 1
                        err_msg = f"Target processing timed out after {int(TARGET_TIMEOUT_SECONDS)}s"
                        unprocessed_targets.append(
                            {
                                "target": target_label,
                                "status": "timeout",
                                "ats_provider": "none",
                                "reason": err_msg,
                            }
                        )
                        Actor.log.warning(f"[{target_label}] {err_msg}")
                        if output_mode == "per_company":
                            clean_dom = normalize_domain(dom or "")
                            cname = derive_company_name_from_domain(clean_dom) if clean_dom else target_label
                            empty_board = ATSBoardResult(
                                provider="none",
                                slug="",
                                board_url="",
                                discovery_method="timeout",
                                found=False,
                                coverage_reason="not_found",
                                error=err_msg,
                            )
                            rec = build_company_record(
                                domain=clean_dom or target_label,
                                company_name=cname,
                                board=empty_board,
                                all_analyzed_jobs=[],
                                matched_jobs=[],
                                scan_status="timeout",
                                error=err_msg,
                            )
                            await Actor.push_data([rec])
                            total_pushed += 1
                    except Exception as exc:
                        status_counts["error"] += 1
                        unprocessed_targets.append(
                            {
                                "target": target_label,
                                "status": "error",
                                "ats_provider": "none",
                                "reason": str(exc),
                            }
                        )
                        Actor.log.error(f"[{target_label}] Unexpected error: {exc}")

            await asyncio.gather(*(worker(dom, ats_u) for dom, ats_u in targets))

        duration_sec = round(time.monotonic() - started_ts, 2)

        if budget_exhausted:
            Actor.log.warning("Run stopped early because maxTotalChargeUsd budget limit was reached.")

        run_stats = {
            "targets_total": len(targets),
            "output_mode": output_mode,
            "max_jobs_per_company": max_jobs_per_company,
            "total_dataset_items": total_pushed,
            "duration_sec": duration_sec,
            "telemetry": telemetry.to_dict(),
            "status_breakdown": dict(status_counts),
            "ats_providers": dict(provider_counts),
            "discovery_methods": dict(discovery_counts),
            "unprocessed_targets": unprocessed_targets,
        }
        await Actor.set_value("RUN_STATS.json", run_stats)

        summary_md = _build_summary_markdown(
            total_targets=len(targets),
            output_mode=output_mode,
            total_dataset_items=total_pushed,
            duration_sec=duration_sec,
            status_counts=status_counts,
            provider_counts=provider_counts,
            discovery_counts=discovery_counts,
            tech_counts=tech_counts,
            charged_events=charged_events,
            telemetry=telemetry,
            unprocessed_targets=unprocessed_targets,
        )
        await Actor.set_value("SUMMARY.md", summary_md, content_type="text/markdown")
        Actor.log.info(
            f"Finished in {duration_sec}s! Pushed {total_pushed} items | "
            f"HTTP={telemetry.requests_total} retries={telemetry.retries_total} failed={telemetry.failed_total}"
        )
