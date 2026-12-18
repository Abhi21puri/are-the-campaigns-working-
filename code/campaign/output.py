"""Official row serialization and evidence citations."""

import csv
from dataclasses import asdict, is_dataclass
from datetime import date
from decimal import Decimal
import json
from pathlib import Path

from .decision import Booking, Candidate
from .decision_evidence import Pool
from .explain import number, supplemental
from .records import CaseEvidence
from .metrics import safety

HEADER = ("case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
          "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale")


def encode(obj) -> str:
    def standard(value):
        if isinstance(value, Decimal):
            return float(value)
        if isinstance(value, date):
            return value.isoformat()
        if is_dataclass(value):
            return asdict(value)
        raise TypeError(type(value).__name__)
    return json.dumps(obj, default=standard, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def identity(c: Candidate) -> dict:
    return {"ad_variant_id": c.ad, "scope": {"scope_id": c.scope.scope_id}}


def citations(case: CaseEvidence, candidates: list[Candidate], pools: dict[str, Pool] | None = None,
              advice=None, analyzed=(), answer_sources=None) -> list[dict]:
    r = case.request
    details = {
        r.case_id: f"Budget ${number(r.budget_usd)}, cutoff {r.as_of}, {r.secondary_metric} "
                   f"{r.secondary_operator} {number(r.secondary_limit_pct)}%.",
        r.campaign_id: f"{case.brief.path} defines {r.success_event}. {case.brief.qualification}",
    }
    if case.shared_cap:
        cap = case.shared_cap
        details[cap.source_id] += (f" The signed USD {number(cap.amount_usd)} shared cap for "
                                   f"{', '.join(cap.ad_ids)} took effect on {cap.effective_on}.")
    comparison_sources = {source for entry in analyzed for source in entry["source_ids"]}
    for c in candidates:
        s = c.scope
        details[c.ad] = "Campaign ad shown in the linked delivery records."
        details[s.scope_id] = (f"{s.region}, {s.audience}, {s.age_band}, {s.language}, {s.channel}. "
                               f"Eligible flag {s.eligible}. Cap USD {number(s.max_spend_usd)}.")
        details[c.delivery_id] = f"{c.ad} in {s.scope_id} spent ${number(c.spend)} on {c.evidence.delivery.delivery_date}."
        for obs in (c.evidence.qualifying, c.evidence.secondary):
            record = obs.report
            if record:
                if obs is c.evidence.qualifying:
                    result = f"{record.event} count {record.count if record.count is not None else 'unknown'}"
                else:
                    result = f"{record.metric} {number(record.numerator)}/{number(record.denominator)}"
                details[record.report_id] = f"{c.delivery_id} {result}, {obs.status} on {record.reported_on}."
        if c.clearance:
            for segment in c.evidence.segments:
                details[segment.segment_report_id] = (f"{c.delivery_id} served {segment.segment_start_ms} to "
                                                       f"{segment.segment_end_ms} ms of the linked original video.")
            if c.clearance.approval_id == r.case_id:
                details[r.case_id] += (f" Current creative condition includes {c.clearance.rule}." if
                                       c.clearance.rule not in details[r.case_id] else "")
        if c.bounds:
            details[r.case_id] += (f" Fixed audit of {c.bounds.denominator} with {c.bounds.adjudicated} adjudicated, "
                                   f"{c.bounds.observed_failures} observed misroutes and at most "
                                   f"{c.bounds.maximum_additional} additional misroutes.")
        if c.audit:
            audit = next(x.report for x in c.evidence.other_secondary
                         if x.report.report_id in c.audit.source_ids)
            details[audit.report_id] = (f"{c.delivery_id} recorded {audit.numerator}/{audit.denominator} "
                                        f"for {audit.metric} on {audit.reported_on}.")
        for obs in c.evidence.funnel:
            row = obs.report
            if row.report_id in comparison_sources or any(
                    word in r.question.lower() for word in ("installs", "order starts", "form-submission")):
                details[row.report_id] = f"{c.delivery_id} recorded {number(row.count)} {row.event} ({obs.status})."
        if c.placement.limit:
            limit = c.placement.limit
            details[limit.limit_id] = (f"{c.ad} in {s.scope_id}, effective {limit.effective_on}. "
                                       f"Cap USD {number(limit.max_spend_usd)}, capacity {number(limit.remaining_capacity)}. {limit.reason}")
    if advice is not None:
        details.update(advice.extra_refs)
    if analyzed or advice is not None and advice.recommendations:
        for ad in case.ads:
            if ad.ad_id in details and ad.ad_source == "campaign":
                details[ad.ad_id] = (f"Catalog asset {', '.join(ad.assets) or 'text only'}. "
                                     f"Recorded copy {ad.ad_copy or 'unavailable'}. CTA {ad.cta or 'unrecorded'}.")
        for x in case.deliveries:
            for a in x.assignments:
                details.setdefault(a.comparison_id, "Published experiment assignment and recorded arm conditions.")
            for v in x.segments:
                details.setdefault(v.segment_report_id, (f"{x.delivery.delivery_id} original window "
                                   f"{v.segment_start_ms} to {v.segment_end_ms} ms, {v.cta_clicks} CTA clicks "
                                   f"and {v.playbacks_at_start} playbacks at start."))
    for pool in dict.fromkeys((pools or {}).values()):
        if pool.comparison_id:
            details[pool.comparison_id] = f"Assignment audit for the delivery blocks. {pool.reason}"
    details.update(answer_sources or {})
    return [{"source_id": key, "detail": text} for key, text in details.items()]


def make_row(case: CaseEvidence, candidates: list[Candidate], bookings: list[Booking],
             left: Decimal, explanation: str, options: list[Candidate] | None = None,
             pools: dict[str, Pool] | None = None, advice=None, analyzed=(), answer_sources=None) -> dict[str, str]:
    allocations = [{**identity(b.candidate), "allocation_usd": b.amount} for b in bookings]
    funded = {b.candidate.delivery_id: b for b in bookings}
    combined = {c.delivery_id: c for c in (options or ()) if c.pool}
    metrics = [{
        **identity(c), "delivery_ids": [c.delivery_id], "spend_usd": c.spend,
        "qualifying_outcomes": c.count, "primary": c.primary, "secondary": c.secondary,
        **supplemental(c, case.request.question.lower()),
        "quality_margin": safety(c.secondary),
        **({"creative_clearance": c.clearance} if c.clearance else {}),
        **({"secondary_bounds": c.bounds} if c.bounds else {}),
        **({"pooled_decision": {"roster": combined[c.delivery_id].pool, "primary": combined[c.delivery_id].primary,
                               "secondary": combined[c.delivery_id].secondary}}
           if c.delivery_id in combined else {}),
        **({"additional_audit": c.audit} if c.audit else {}),
        **({"historical_finance": c.historical, "finance_source_id": c.finance_source}
           if c.historical else {}),
        **({"quoted_projection": {"status": "projected", "amount_usd": c.price,
                                   "outcomes": c.projected_count, "financials": c.projected_net,
                                   "source_id": c.price_source}}
           if c.projected_count is not None else {}),
        **({"booking_projection": funded[c.delivery_id].projection}
           if c.delivery_id in funded and funded[c.delivery_id].projection else {}),
    } for c in candidates]
    return dict(zip(HEADER, (case.request.case_id, encode(allocations), format(left, ".2f"),
                             encode(metrics), encode(advice.recommendations if advice else []),
                             encode([*analyzed, *(advice.proposed if advice else [])]),
                             encode(citations(case, candidates, pools, advice, analyzed, answer_sources)), explanation),
                    strict=True))


def write_samples(path: Path, rows: list[dict[str, str]]) -> None:
    if path.name != "recommendations.csv":
        raise ValueError("Sample diagnostics only writes diagnostic recommendations.csv")
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=HEADER, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
