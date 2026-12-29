from collections import Counter
from typing import Any, Dict, List, Optional, Sequence

from .ats_clients import ATSBoardResult
from .jd_analyzer import AnalyzedJob, is_posted_within_days


def _compute_hiring_velocity_tier(open_jobs_total: int, jobs_14d: int) -> str:
    if open_jobs_total <= 0:
        return "None"
    if jobs_14d >= 10 or open_jobs_total >= 40:
        return "Aggressive"
    if jobs_14d >= 3 or open_jobs_total >= 10:
        return "Active"
    return "Selective"


def _compute_buying_intent_signals(
    analyzed_jobs: Sequence[AnalyzedJob],
    velocity_tier: str,
    remote_share_pct: float,
) -> List[str]:
    signals: List[str] = []
    if not analyzed_jobs:
        return signals

    leader_levels = {"C-Level", "VP", "Head", "Director"}
    depts = Counter(j.department for j in analyzed_jobs)

    if any(j.department == "Marketing" and j.seniority_level in leader_levels for j in analyzed_jobs):
        signals.append("HIRING_MARKETING_LEADER")
    elif depts.get("Marketing", 0) > 0:
        signals.append("HIRING_MARKETING_ROLES")

    if depts.get("RevOps", 0) > 0:
        signals.append("HIRING_REVOPS")

    if depts.get("Data & Analytics", 0) > 0:
        signals.append("HIRING_DATA_OR_ANALYTICS")

    if depts.get("Sales / GTM", 0) > 0:
        signals.append("HIRING_GTM_OR_SALES")

    if depts.get("Security & IT", 0) > 0:
        signals.append("HIRING_SECURITY_OR_IT")

    if any(j.has_migration_intent for j in analyzed_jobs):
        signals.append("MIGRATION_OR_GREENFIELD_PROJECT")

    if remote_share_pct >= 50.0 and len(analyzed_jobs) >= 3:
        signals.append("REMOTE_FIRST_HIRING")

    if velocity_tier == "Aggressive":
        signals.append("AGGRESSIVE_EXPANSION")

    return signals


def build_job_record(
    *,
    domain: str,
    company_name: str,
    board: ATSBoardResult,
    job: AnalyzedJob,
    include_full_description: bool = False,
) -> Dict[str, Any]:
    """Формує нормалізований запис для режиму outputMode='per_job'."""
    snippet = job.clean_text[:320].strip()
    if len(job.clean_text) > 320:
        snippet += "..."

    record: Dict[str, Any] = {
        "domain": domain,
        "company_name": company_name,
        "ats_provider": board.provider,
        "ats_slug": board.slug,
        "ats_board_url": board.board_url,
        "job_id": job.raw.job_id,
        "job_title": job.raw.title,
        "department": job.department,
        "seniority_level": job.seniority_level,
        "work_mode": job.work_mode,
        "location": job.raw.location_raw,
        "salary_min": job.salary_min,
        "salary_max": job.salary_max,
        "salary_currency": job.salary_currency,
        "salary_period": job.salary_period,
        "mentioned_technologies": job.mentioned_technologies,
        "tech_stack_by_category": job.tech_by_category,
        "tech_evidence": list(job.tech_evidence.values())[:10],
        "has_migration_or_greenfield_intent": job.has_migration_intent,
        "posted_at": job.raw.posted_at,
        "job_url": job.raw.job_url,
        "description_snippet": snippet,
    }
    if include_full_description:
        record["description_full"] = job.clean_text

    return record


def build_company_record(
    *,
    domain: str,
    company_name: str,
    board: ATSBoardResult,
    all_analyzed_jobs: Sequence[AnalyzedJob],
    matched_jobs: Sequence[AnalyzedJob],
    scan_status: str,
    error: Optional[str] = None,
) -> Dict[str, Any]:
    """Формує компактний агрегований запис для режиму outputMode='per_company' (Clay / RevOps)."""
    jobs_analyzed = len(all_analyzed_jobs)
    open_jobs_total = max(board.total_jobs_on_board, jobs_analyzed) if board.found else 0
    jobs_matched_filters = len(matched_jobs)
    jobs_14d = sum(1 for j in all_analyzed_jobs if is_posted_within_days(j.posted_dt, 14))
    velocity_tier = _compute_hiring_velocity_tier(open_jobs_total, jobs_14d)

    # Розбивка по відділах (сортування від більшого до меншого)
    dept_counts = Counter(j.department for j in matched_jobs)
    hiring_departments = dict(dept_counts.most_common())

    # Агрегація тех-стеку та цитат-доказів по всіх релевантних вакансіях
    tech_freq: Counter[str] = Counter()
    tech_by_category: Dict[str, List[str]] = {}
    tech_evidence_map: Dict[str, str] = {}

    for job in matched_jobs:
        for tech in job.mentioned_technologies:
            tech_freq[tech] += 1
        for cat, techs in job.tech_by_category.items():
            bucket = tech_by_category.setdefault(cat, [])
            for t in techs:
                if t not in bucket:
                    bucket.append(t)
        for tech, ev in job.tech_evidence.items():
            if tech not in tech_evidence_map:
                tech_evidence_map[tech] = ev

    detected_tech_stack = [tech for tech, _ in tech_freq.most_common()]
    tech_evidence = [tech_evidence_map[t] for t in detected_tech_stack[:15] if t in tech_evidence_map]

    # Зарплатні межі (лише річні USD для чистої аналітики без валютних викривлень)
    usd_mins = [
        j.salary_min
        for j in matched_jobs
        if j.salary_min is not None and j.salary_currency == "USD" and j.salary_period == "yearly"
    ]
    usd_maxs = [
        j.salary_max
        for j in matched_jobs
        if j.salary_max is not None and j.salary_currency == "USD" and j.salary_period == "yearly"
    ]
    salary_min_usd = int(round(min(usd_mins))) if usd_mins else None
    salary_max_usd = int(round(max(usd_maxs))) if usd_maxs else None

    # Частка віддалених вакансій
    remote_count = sum(1 for j in matched_jobs if j.work_mode == "Remote")
    remote_share_pct = round((remote_count / jobs_matched_filters) * 100.0, 1) if jobs_matched_filters > 0 else 0.0

    buying_intent_signals = _compute_buying_intent_signals(
        matched_jobs, velocity_tier, remote_share_pct
    )

    # Топ-5 найсвіжіших релевантних вакансій
    sorted_jobs = sorted(
        matched_jobs,
        key=lambda j: (j.posted_dt.timestamp() if j.posted_dt else 0.0, len(j.mentioned_technologies)),
        reverse=True,
    )
    top_matching_jobs = [
        {
            "job_title": j.raw.title,
            "department": j.department,
            "seniority_level": j.seniority_level,
            "work_mode": j.work_mode,
            "location": j.raw.location_raw,
            "posted_at": j.raw.posted_at,
            "job_url": j.raw.job_url,
        }
        for j in sorted_jobs[:5]
    ]

    return {
        "domain": domain,
        "company_name": company_name,
        "scan_status": scan_status,
        "ats_provider": board.provider if board.found else "none",
        "ats_slug": board.slug if board.found else "",
        "ats_board_url": board.board_url if board.found else "",
        "open_jobs_total": open_jobs_total,
        "jobs_analyzed": jobs_analyzed,
        "jobs_matched_filters": jobs_matched_filters,
        "jobs_posted_last_14d": jobs_14d,
        "hiring_velocity_tier": velocity_tier,
        "hiring_departments": hiring_departments,
        "detected_tech_stack": detected_tech_stack,
        "tech_stack_by_category": tech_by_category,
        "tech_evidence": tech_evidence,
        "buying_intent_signals": buying_intent_signals,
        "salary_min_usd": salary_min_usd,
        "salary_max_usd": salary_max_usd,
        "remote_jobs_share_pct": remote_share_pct,
        "top_matching_jobs": top_matching_jobs,
        "error": error,
    }
