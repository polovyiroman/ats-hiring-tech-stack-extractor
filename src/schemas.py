from collections import Counter
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .ats_clients import ATSBoardResult
from .jd_analyzer import MENTION_PRIORITY, AnalyzedJob, TechMention, is_posted_within_days


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_now_iso() -> str:
    return _utc_now().isoformat().replace("+00:00", "Z")


def _compute_hiring_velocity_tier(
    open_jobs_total: int,
    jobs_14d: int,
    velocity_14d_pct: float,
) -> str:
    """
    Прозора методика hiring_velocity_tier (поєднує абсолютний темп і відносну швидкість):
    - None: 0 відкритих вакансій
    - Aggressive: >= 10 нових за 14д АБО (>= 5 нових за 14д І (velocity >= 20% АБО >= 50 відкритих))
    - Active: >= 3 нових за 14д АБО >= 10 відкритих вакансій
    - Selective: 1..9 відкритих вакансій та < 3 нових за 14д
    """
    if open_jobs_total <= 0:
        return "None"
    if jobs_14d >= 10 or (jobs_14d >= 5 and (velocity_14d_pct >= 20.0 or open_jobs_total >= 50)):
        return "Aggressive"
    if jobs_14d >= 3 or open_jobs_total >= 10:
        return "Active"
    return "Selective"


def _pick_sample_job(jobs: Sequence[AnalyzedJob]) -> AnalyzedJob:
    """Обирає найсвіжішу вакансію зі списку як доказовий приклад."""
    return max(
        jobs,
        key=lambda j: (j.posted_dt.timestamp() if j.posted_dt else 0.0, len(j.mentioned_technologies)),
    )


def _classify_signal_recency(base_confidence: str, age_days: Optional[int]) -> Tuple[str, str]:
    """Повертає (final_confidence, signal_status: active | stale | expired)."""
    if age_days is None:
        return (base_confidence, "active")
    if age_days > 90:
        return ("low", "expired")
    if age_days > 45:
        final_conf = "medium" if base_confidence == "high" else base_confidence
        return (final_conf, "stale")
    return (base_confidence, "active")


def _compute_hiring_signals(
    analyzed_jobs: Sequence[AnalyzedJob],
    open_jobs_total: int,
    jobs_14d: int,
    velocity_14d_pct: float,
    velocity_tier: str,
    remote_share_pct: float,
) -> Tuple[List[str], List[Dict[str, Any]]]:
    """
    Повертає (список активних кодів hiring_signals, повний список signal_evidence).
    Прострочені ('expired', >90 днів) сигнали не потрапляють до hiring_signals,
    але залишаються у signal_evidence зі статусом 'expired' для прозорості.
    """
    signals: List[str] = []
    evidence: List[Dict[str, Any]] = []
    if not analyzed_jobs:
        return (signals, evidence)

    now = _utc_now()
    leader_levels = {"C-Level", "VP", "Head", "Director"}

    def add_signal(
        code: str,
        confidence: str,
        reason: str,
        matching_jobs: Sequence[AnalyzedJob],
        extra_snippet: str = "",
        apply_decay: bool = True,
    ) -> None:
        sample = _pick_sample_job(matching_jobs)
        age_days: Optional[int] = None
        if sample.posted_dt is not None:
            age_days = max(0, int((now - sample.posted_dt).total_seconds() // 86400))

        if apply_decay:
            final_conf, status = _classify_signal_recency(confidence, age_days)
        else:
            final_conf, status = (confidence, "active")

        if status != "expired":
            signals.append(code)

        item: Dict[str, Any] = {
            "signal": code,
            "signal_status": status,
            "confidence": final_conf,
            "reason": reason,
            "matching_jobs_count": len(matching_jobs),
            "sample_job_title": sample.raw.title,
            "sample_posted_at": sample.raw.posted_at,
            "sample_age_days": age_days,
            "sample_job_url": sample.raw.job_url,
        }
        if extra_snippet:
            item["evidence_snippet"] = extra_snippet
        evidence.append(item)

    # 1. Marketing leader / Marketing roles
    mkt_leaders = [
        j for j in analyzed_jobs if j.department == "Marketing" and j.seniority_level in leader_levels
    ]
    mkt_all = [j for j in analyzed_jobs if j.department == "Marketing"]
    if mkt_leaders:
        sample = _pick_sample_job(mkt_leaders)
        add_signal(
            "HIRING_MARKETING_LEADER",
            "high",
            f"Hiring {len(mkt_leaders)} senior marketing leader(s), e.g. '{sample.raw.title}'",
            mkt_leaders,
        )
    elif mkt_all:
        add_signal(
            "HIRING_MARKETING_ROLES",
            "medium",
            f"Hiring {len(mkt_all)} marketing role(s)",
            mkt_all,
        )

    # 2. RevOps
    revops_jobs = [j for j in analyzed_jobs if j.department == "RevOps"]
    if revops_jobs:
        sample = _pick_sample_job(revops_jobs)
        add_signal(
            "HIRING_REVOPS",
            "high",
            f"Hiring {len(revops_jobs)} RevOps / CRM Ops role(s), e.g. '{sample.raw.title}'",
            revops_jobs,
        )

    # 3. Data & Analytics
    data_jobs = [j for j in analyzed_jobs if j.department == "Data & Analytics"]
    if data_jobs:
        sample = _pick_sample_job(data_jobs)
        add_signal(
            "HIRING_DATA_OR_ANALYTICS",
            "high" if len(data_jobs) >= 2 else "medium",
            f"Hiring {len(data_jobs)} Data & Analytics role(s), e.g. '{sample.raw.title}'",
            data_jobs,
        )

    # 4. Sales / GTM
    gtm_jobs = [j for j in analyzed_jobs if j.department == "Sales / GTM"]
    if gtm_jobs:
        add_signal(
            "HIRING_GTM_OR_SALES",
            "high" if len(gtm_jobs) >= 5 else "medium",
            f"Hiring {len(gtm_jobs)} Sales / GTM role(s)",
            gtm_jobs,
        )

    # 5. Security & IT
    sec_jobs = [j for j in analyzed_jobs if j.department == "Security & IT"]
    if sec_jobs:
        sample = _pick_sample_job(sec_jobs)
        add_signal(
            "HIRING_SECURITY_OR_IT",
            "medium",
            f"Hiring {len(sec_jobs)} Security / IT role(s), e.g. '{sample.raw.title}'",
            sec_jobs,
        )

    # 6. Active migration / greenfield project
    mig_jobs = [j for j in analyzed_jobs if j.has_migration_intent]
    if mig_jobs:
        sample = _pick_sample_job(mig_jobs)
        add_signal(
            "MIGRATION_OR_GREENFIELD_PROJECT",
            "high",
            f"Active migration, rollout, or greenfield build described in {len(mig_jobs)} JD(s)",
            mig_jobs,
            extra_snippet=sample.migration_evidence_snippet,
        )

    # 7. Remote-first hiring
    remote_jobs = [j for j in analyzed_jobs if j.work_mode == "Remote"]
    if remote_share_pct >= 50.0 and len(analyzed_jobs) >= 3 and remote_jobs:
        add_signal(
            "REMOTE_FIRST_HIRING",
            "high",
            f"{remote_share_pct}% of analyzed roles ({len(remote_jobs)}/{len(analyzed_jobs)}) are Remote",
            remote_jobs,
            apply_decay=False,
        )

    # 8. Aggressive expansion (тільки при поєднанні обсягу й свіжої динаміки)
    if velocity_tier == "Aggressive":
        add_signal(
            "AGGRESSIVE_EXPANSION",
            "high",
            f"{open_jobs_total} open roles on ATS board ({jobs_14d} posted in last 14 days, {velocity_14d_pct}%)",
            analyzed_jobs,
            apply_decay=False,
        )

    return (signals, evidence)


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

    tech_details = [
        {
            "tech": m.tech,
            "category": m.category,
            "mention_type": m.mention_type,
            "confidence": m.confidence,
            "evidence_snippet": m.snippet,
        }
        for m in job.tech_mentions.values()
    ]

    record: Dict[str, Any] = {
        "data_as_of": _utc_now_iso(),
        "domain": domain,
        "company_name": company_name,
        "ats_provider": board.provider,
        "ats_slug": board.slug,
        "ats_board_url": board.board_url,
        "ats_discovery_method": board.discovery_method,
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
        "tech_stack_details": tech_details,
        "has_migration_or_greenfield_intent": job.has_migration_intent,
        "migration_evidence_snippet": job.migration_evidence_snippet or None,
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
    """Формує доказовий агрегований запис для режиму outputMode='per_company' (Clay / RevOps)."""
    jobs_analyzed = len(all_analyzed_jobs)
    open_jobs_total = max(board.total_jobs_on_board, jobs_analyzed) if board.found else 0
    jobs_coverage_pct = (
        round((jobs_analyzed / open_jobs_total) * 100.0, 1) if open_jobs_total > 0 else 0.0
    )
    jobs_matched_filters = len(matched_jobs)
    jobs_14d = sum(1 for j in all_analyzed_jobs if is_posted_within_days(j.posted_dt, 14))
    velocity_14d_pct = (
        round((jobs_14d / jobs_analyzed) * 100.0, 1) if jobs_analyzed > 0 else 0.0
    )
    velocity_tier = _compute_hiring_velocity_tier(open_jobs_total, jobs_14d, velocity_14d_pct)

    dept_counts = Counter(j.department for j in matched_jobs)
    hiring_departments = dict(dept_counts.most_common())

    tech_freq: Counter[str] = Counter()
    tech_by_category: Dict[str, List[str]] = {}
    best_mention_by_tech: Dict[str, TechMention] = {}

    for job in matched_jobs:
        for tech in job.mentioned_technologies:
            tech_freq[tech] += 1
        for cat, techs in job.tech_by_category.items():
            bucket = tech_by_category.setdefault(cat, [])
            for t in techs:
                if t not in bucket:
                    bucket.append(t)
        for tech, mention in job.tech_mentions.items():
            existing = best_mention_by_tech.get(tech)
            if existing is None or MENTION_PRIORITY[mention.mention_type] > MENTION_PRIORITY[existing.mention_type]:
                best_mention_by_tech[tech] = mention

    detected_tech_stack = sorted(
        tech_freq.keys(),
        key=lambda t: (
            MENTION_PRIORITY.get(best_mention_by_tech[t].mention_type, 0) if t in best_mention_by_tech else 0,
            tech_freq[t],
        ),
        reverse=True,
    )

    tech_stack_details: List[Dict[str, Any]] = []
    confirmed_tech_stack: List[str] = []
    confirmed_tech_stack_by_category: Dict[str, List[str]] = {}

    for tech in detected_tech_stack:
        m = best_mention_by_tech[tech]
        count = tech_freq[tech]
        if m.mention_type == "internal_stack":
            final_conf = "high"
            confirmed_tech_stack.append(tech)
            confirmed_tech_stack_by_category.setdefault(m.category, []).append(tech)
        elif m.mention_type == "candidate_skill":
            final_conf = "high" if count >= 4 else "medium"
        else:
            final_conf = "medium" if count >= 3 else "low"

        tech_stack_details.append(
            {
                "tech": tech,
                "category": m.category,
                "mention_type": m.mention_type,
                "confidence": final_conf,
                "jobs_count": count,
                "sample_job_title": m.job_title,
                "sample_job_url": m.job_url,
                "evidence_snippet": m.snippet,
            }
        )

    usd_yearly_jobs = [
        j
        for j in matched_jobs
        if j.salary_currency == "USD"
        and j.salary_period == "yearly"
        and (j.salary_min is not None or j.salary_max is not None)
    ]
    usd_mins = [j.salary_min for j in usd_yearly_jobs if j.salary_min is not None]
    usd_maxs = [j.salary_max for j in usd_yearly_jobs if j.salary_max is not None]
    salary_min_usd = int(round(min(usd_mins))) if usd_mins else None
    salary_max_usd = int(round(max(usd_maxs))) if usd_maxs else None
    salary_jobs_count = len(usd_yearly_jobs)
    salary_basis = "USD_yearly_only" if salary_jobs_count > 0 else None

    wm_counts = Counter(j.work_mode for j in matched_jobs)
    work_mode_breakdown = {
        "Remote": wm_counts.get("Remote", 0),
        "Hybrid": wm_counts.get("Hybrid", 0),
        "On-site": wm_counts.get("On-site", 0),
        "Unspecified": wm_counts.get("Unspecified", 0),
    }
    remote_share_pct = (
        round((work_mode_breakdown["Remote"] / jobs_matched_filters) * 100.0, 1)
        if jobs_matched_filters > 0
        else 0.0
    )

    hiring_signals, signal_evidence = _compute_hiring_signals(
        matched_jobs,
        open_jobs_total,
        jobs_14d,
        velocity_14d_pct,
        velocity_tier,
        remote_share_pct,
    )

    sorted_jobs = sorted(
        matched_jobs,
        key=lambda j: (j.posted_dt.timestamp() if j.posted_dt else 0.0, len(j.mentioned_technologies)),
        reverse=True,
    )
    top_matching_jobs = [
        {
            "job_id": j.raw.job_id,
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
        "data_as_of": _utc_now_iso(),
        "domain": domain,
        "company_name": company_name,
        "scan_status": scan_status,
        "ats_provider": board.provider if board.found else "none",
        "ats_slug": board.slug if board.found else "",
        "ats_board_url": board.board_url if board.found else "",
        "ats_discovery_method": board.discovery_method,
        "open_jobs_total": open_jobs_total,
        "jobs_analyzed": jobs_analyzed,
        "jobs_coverage_pct": jobs_coverage_pct,
        "jobs_matched_filters": jobs_matched_filters,
        "jobs_posted_last_14d": jobs_14d,
        "hiring_velocity_14d_pct": velocity_14d_pct,
        "hiring_velocity_tier": velocity_tier,
        "hiring_departments": hiring_departments,
        "confirmed_tech_stack": confirmed_tech_stack,
        "confirmed_tech_stack_by_category": confirmed_tech_stack_by_category,
        "detected_tech_stack": detected_tech_stack,
        "tech_stack_by_category": tech_by_category,
        "tech_stack_details": tech_stack_details,
        "hiring_signals": hiring_signals,
        "signal_evidence": signal_evidence,
        "salary_min_usd": salary_min_usd,
        "salary_max_usd": salary_max_usd,
        "salary_jobs_count": salary_jobs_count,
        "salary_basis": salary_basis,
        "remote_jobs_share_pct": remote_share_pct,
        "work_mode_breakdown": work_mode_breakdown,
        "top_matching_jobs": top_matching_jobs,
        "error": error,
    }
