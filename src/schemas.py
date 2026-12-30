import re
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .ats_clients import ATSBoardResult
from .jd_analyzer import (
    MENTION_PRIORITY,
    AnalyzedJob,
    BuyingIntentMatch,
    TechMention,
    is_posted_within_days,
)

NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_now_iso() -> str:
    return _utc_now().isoformat().replace("+00:00", "Z")


def _normalize_evidence_fingerprint(snippet: str) -> str:
    """Нормалізує цитату для дедуплікації однакових шаблонних блоків 'Our Stack'."""
    return NON_ALNUM_RE.sub(" ", (snippet or "").lower()).strip()


def _compute_hiring_velocity_tier(
    open_jobs_total: int,
    jobs_14d: int,
    velocity_14d_pct: float,
) -> str:
    if open_jobs_total <= 0:
        return "None"
    if jobs_14d >= 10 or (jobs_14d >= 5 and (velocity_14d_pct >= 20.0 or open_jobs_total >= 50)):
        return "Aggressive"
    if jobs_14d >= 3 or open_jobs_total >= 10:
        return "Active"
    return "Selective"


def _pick_sample_job(jobs: Sequence[AnalyzedJob]) -> AnalyzedJob:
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
    velocity_basis: str,
    velocity_tier: str,
    remote_share_pct: float,
) -> Tuple[List[str], List[Dict[str, Any]]]:
    """Повертає сигнали активності найму (hiring_signals, signal_evidence)."""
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
        add_signal("HIRING_MARKETING_ROLES", "medium", f"Hiring {len(mkt_all)} marketing role(s)", mkt_all)

    revops_jobs = [j for j in analyzed_jobs if j.department == "RevOps"]
    if revops_jobs:
        sample = _pick_sample_job(revops_jobs)
        add_signal(
            "HIRING_REVOPS",
            "high",
            f"Hiring {len(revops_jobs)} RevOps / CRM Ops role(s), e.g. '{sample.raw.title}'",
            revops_jobs,
        )

    data_jobs = [j for j in analyzed_jobs if j.department == "Data & Analytics"]
    if data_jobs:
        sample = _pick_sample_job(data_jobs)
        add_signal(
            "HIRING_DATA_OR_ANALYTICS",
            "high" if len(data_jobs) >= 2 else "medium",
            f"Hiring {len(data_jobs)} Data & Analytics role(s), e.g. '{sample.raw.title}'",
            data_jobs,
        )

    gtm_jobs = [j for j in analyzed_jobs if j.department == "Sales / GTM"]
    if gtm_jobs:
        add_signal(
            "HIRING_GTM_OR_SALES",
            "high" if len(gtm_jobs) >= 5 else "medium",
            f"Hiring {len(gtm_jobs)} Sales / GTM role(s)",
            gtm_jobs,
        )

    sec_jobs = [j for j in analyzed_jobs if j.department == "Security & IT"]
    if sec_jobs:
        sample = _pick_sample_job(sec_jobs)
        add_signal(
            "HIRING_SECURITY_OR_IT",
            "medium",
            f"Hiring {len(sec_jobs)} Security / IT role(s), e.g. '{sample.raw.title}'",
            sec_jobs,
        )

    remote_jobs = [j for j in analyzed_jobs if j.work_mode == "Remote"]
    if remote_share_pct >= 50.0 and len(analyzed_jobs) >= 3 and remote_jobs:
        add_signal(
            "REMOTE_FIRST_HIRING",
            "high",
            f"{remote_share_pct}% of analyzed roles ({len(remote_jobs)}/{len(analyzed_jobs)}) are Remote",
            remote_jobs,
            apply_decay=False,
        )

    if velocity_tier == "Aggressive":
        if velocity_basis == "observed_sample":
            exp_reason = (
                f"{open_jobs_total} open roles on ATS board "
                f"({jobs_14d} of {len(analyzed_jobs)} analyzed posted in last 14 days; "
                f"observed sample velocity {velocity_14d_pct}%)"
            )
        else:
            exp_reason = (
                f"{open_jobs_total} open roles on ATS board "
                f"({jobs_14d} posted in last 14 days, {velocity_14d_pct}%)"
            )
        add_signal(
            "AGGRESSIVE_EXPANSION",
            "high",
            exp_reason,
            analyzed_jobs,
            apply_decay=False,
        )

    return (signals, evidence)


def _compute_buying_intent_signals(
    analyzed_jobs: Sequence[AnalyzedJob],
) -> Tuple[str, List[Dict[str, Any]]]:
    """
    Формує окремий доказовий блок buying_intent_signals (лише проєктні тригери з цитатою).
    Якщо доказів немає — повертає ('insufficient_evidence', []).
    """
    grouped: Dict[str, List[Tuple[AnalyzedJob, BuyingIntentMatch]]] = {}
    for job in analyzed_jobs:
        for bi in job.buying_intents:
            grouped.setdefault(bi.signal, []).append((job, bi))

    if not grouped:
        return ("insufficient_evidence", [])

    now = _utc_now()
    intent_records: List[Dict[str, Any]] = []
    has_active_or_stale = False

    for code, pairs in grouped.items():
        best_job, best_bi = max(
            pairs,
            key=lambda p: p[0].posted_dt.timestamp() if p[0].posted_dt else 0.0,
        )
        age_days: Optional[int] = None
        if best_job.posted_dt is not None:
            age_days = max(0, int((now - best_job.posted_dt).total_seconds() // 86400))

        final_conf, status = _classify_signal_recency("high", age_days)
        if status != "expired":
            has_active_or_stale = True

        intent_records.append(
            {
                "signal": code,
                "signal_status": status,
                "confidence": final_conf,
                "commercial_relevance": best_bi.commercial_relevance,
                "buying_intent_confirmed": False,
                "matching_jobs_count": len(pairs),
                "sample_job_title": best_bi.job_title,
                "sample_posted_at": best_bi.posted_at,
                "sample_age_days": age_days,
                "sample_job_url": best_bi.job_url,
                "evidence_snippet": best_bi.snippet,
            }
        )

    status_label = "detected" if has_active_or_stale else "insufficient_evidence"
    return (status_label, intent_records)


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
            "sample_job_title": m.job_title,
            "sample_job_url": m.job_url,
        }
        for m in job.tech_mentions.values()
    ]

    confirmed_job_tech = [m.tech for m in job.tech_mentions.values() if m.mention_type == "currently_used"]

    buying_intent_list = [
        {
            "signal": bi.signal,
            "commercial_relevance": bi.commercial_relevance,
            "buying_intent_confirmed": False,
            "evidence_snippet": bi.snippet,
            "job_url": bi.job_url,
            "posted_at": bi.posted_at,
        }
        for bi in job.buying_intents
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
        "salary_type": job.salary_type,
        "salary_raw_text": job.salary_raw_text,
        "confirmed_tech_stack": confirmed_job_tech,
        "mentioned_technologies": job.mentioned_technologies,
        "tech_stack_details": tech_details,
        "buying_intent_status": "detected" if buying_intent_list else "insufficient_evidence",
        "buying_intent_signals": buying_intent_list,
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
    """Формує доказовий агрегований запис для режиму outputMode='per_company'."""
    jobs_analyzed = len(all_analyzed_jobs)
    open_jobs_total = max(board.total_jobs_on_board, jobs_analyzed) if board.found else 0
    jobs_coverage_pct = (
        round((jobs_analyzed / open_jobs_total) * 100.0, 1) if open_jobs_total > 0 else 0.0
    )
    jobs_matched_filters = len(matched_jobs)
    jobs_14d = sum(1 for j in all_analyzed_jobs if is_posted_within_days(j.posted_dt, 14))

    observed_velocity_14d_pct = (
        round((jobs_14d / jobs_analyzed) * 100.0, 1) if jobs_analyzed > 0 else 0.0
    )
    is_full_board_coverage = bool(
        board.found and open_jobs_total > 0 and not board.truncated and jobs_coverage_pct >= 95.0
    )
    board_velocity_14d_pct: Optional[float] = (
        round((jobs_14d / open_jobs_total) * 100.0, 1) if is_full_board_coverage else None
    )
    velocity_basis = (
        "full_board"
        if is_full_board_coverage
        else ("observed_sample" if jobs_analyzed > 0 else "none")
    )
    velocity_14d_pct = (
        board_velocity_14d_pct if board_velocity_14d_pct is not None else observed_velocity_14d_pct
    )
    velocity_tier = _compute_hiring_velocity_tier(open_jobs_total, jobs_14d, velocity_14d_pct)

    dept_counts = Counter(j.department for j in matched_jobs)
    hiring_departments = dict(dept_counts.most_common())

    tech_freq: Counter[str] = Counter()
    detected_by_category: Dict[str, List[str]] = {}
    best_mention_by_tech: Dict[str, TechMention] = {}
    unique_evidence_by_tech: Dict[str, Set[str]] = {}

    for job in matched_jobs:
        for tech in job.mentioned_technologies:
            tech_freq[tech] += 1
        for cat, techs in job.tech_by_category.items():
            bucket = detected_by_category.setdefault(cat, [])
            for t in techs:
                if t not in bucket:
                    bucket.append(t)
        for tech, mention in job.tech_mentions.items():
            fp = _normalize_evidence_fingerprint(mention.snippet)
            if fp:
                unique_evidence_by_tech.setdefault(tech, set()).add(fp)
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
        unique_ev_count = max(1, len(unique_evidence_by_tech.get(tech) or set()))

        if m.mention_type == "currently_used":
            final_conf = "high"
            confirmed_tech_stack.append(tech)
            confirmed_tech_stack_by_category.setdefault(m.category, []).append(tech)
        elif m.mention_type == "required":
            final_conf = "high" if count >= 4 else "medium"
        elif m.mention_type == "preferred":
            final_conf = "medium"
        else:
            final_conf = "medium" if count >= 3 else "low"

        tech_stack_details.append(
            {
                "tech": tech,
                "category": m.category,
                "mention_type": m.mention_type,
                "confidence": final_conf,
                "jobs_count": count,
                "unique_evidence_count": unique_ev_count,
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
        velocity_basis,
        velocity_tier,
        remote_share_pct,
    )

    buying_intent_status, buying_intent_signals = _compute_buying_intent_signals(matched_jobs)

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
            "salary_min": j.salary_min,
            "salary_max": j.salary_max,
            "salary_currency": j.salary_currency,
            "salary_period": j.salary_period,
            "salary_type": j.salary_type,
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
        "jobs_truncated": board.truncated if board.found else False,
        "coverage_reason": board.coverage_reason if board.found else "not_found",
        "jobs_matched_filters": jobs_matched_filters,
        "jobs_posted_last_14d": jobs_14d,
        "hiring_velocity_14d_pct": velocity_14d_pct,
        "observed_hiring_velocity_14d_pct": observed_velocity_14d_pct,
        "board_hiring_velocity_14d_pct": board_velocity_14d_pct,
        "hiring_velocity_basis": velocity_basis,
        "hiring_velocity_tier": velocity_tier,
        "hiring_departments": hiring_departments,
        "confirmed_tech_stack": confirmed_tech_stack,
        "confirmed_tech_stack_by_category": confirmed_tech_stack_by_category,
        "detected_tech_stack": detected_tech_stack,
        "detected_tech_stack_by_category": detected_by_category,
        "tech_stack_details": tech_stack_details,
        "hiring_signals": hiring_signals,
        "signal_evidence": signal_evidence,
        "buying_intent_status": buying_intent_status,
        "buying_intent_signals": buying_intent_signals,
        "salary_min_usd": salary_min_usd,
        "salary_max_usd": salary_max_usd,
        "salary_jobs_count": salary_jobs_count,
        "salary_basis": salary_basis,
        "remote_jobs_share_pct": remote_share_pct,
        "work_mode_breakdown": work_mode_breakdown,
        "top_matching_jobs": top_matching_jobs,
        "error": error,
    }
