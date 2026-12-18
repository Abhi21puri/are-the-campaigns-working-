"""Compose a deterministic decision and its observable trace."""

from dataclasses import asdict, dataclass
from decimal import Decimal
from time import perf_counter

from .api import EvidenceEngine, _default_engine
from .comparisons import completed
from .creative_advice import make_advice
from .decision import assess, funding_options, requirements
from .decision_evidence import reconcile
from .optimization import optimize
from .explain import decision_lead, rationale
from .output import HEADER, make_row
from .request_findings import assess_questions, pending_evidence


@dataclass(frozen=True)
class Plan:
    row: dict[str, str]
    trace: dict


def _sanity_check(case, bookings, left, row):
    if tuple(row) != HEADER or row["case_id"] != case.request.case_id:
        return ["Planner emitted the wrong schema or request ID."]
    if not left.is_finite() or left < 0 or left != left.quantize(Decimal(".01")):
        return ["Planner balance must be a nonnegative cent amount."]
    if len({b.candidate.key for b in bookings}) != len(bookings) or any(
            not b.candidate.funding_eligible or not b.amount.is_finite() or b.amount <= 0
            or b.amount != b.amount.quantize(Decimal(".01")) for b in bookings):
        return ["Planner bookings must be unique approved positive cent amounts."]
    if left + sum(b.amount for b in bookings) != case.request.budget_usd:
        return ["Planner bookings and balance do not reconcile to the request budget."]
    return []


def plan_case(case_id: str, engine: EvidenceEngine | None = None) -> Plan:
    start = perf_counter()
    engine = engine or _default_engine()
    retrieval = engine.retrieve(case_id)
    case = retrieval.evidence
    rules = requirements(case)
    candidates = assess(case, rules, engine.config)
    pools = reconcile(case)
    options = funding_options(case, candidates, rules, pools)
    new_unfinished = ("creative clearance unverified",) if any(
        c.clearance and c.clearance.status == "unverified" for c in candidates) else ()
    bookings, left, optimization = optimize(case, options, rules.terms)
    analyzed = completed(case, candidates, options, bookings, pools)
    advice = make_advice(case, options, bookings, engine.config, left)
    questions, answer_sources = assess_questions(case, candidates, bookings, advice, analyzed)
    pending = list(pending_evidence(candidates, case.request))
    deferred_zero = any("Settled-zero" in item for item in advice.deferred)
    unfinished = [*rules.advanced, *rules.other, *new_unfinished]
    unfinished.extend(kind for kind, answer in questions.items() if not answer["resolved"])
    if advice.requested and not advice.recommendations and not deferred_zero:
        unfinished.append("creative recommendation")
    if advice.followup_requested and not advice.proposed and not deferred_zero:
        unfinished.append("follow-up design")
    if (not analyzed and any(x.assignments for x in case.deliveries)):
        unfinished.append("completed comparison evidence")
    if advice.phase08 and (not advice.proposed or advice.proposed[0].get("feasibility_status") == "unresolved"):
        unfinished.append("proposed-test feasibility")
    test = advice.proposed[0] if advice.proposed else None
    notes = [decision_lead(bookings, left), rationale(case, options, bookings, left, rules, optimization, test),
             *(answer["note"] for answer in questions.values()), *pending, *advice.notes]
    if deferred_zero or any(k in unfinished for k in ("creative recommendation", "follow-up design", "proposed-test feasibility")):
        notes.extend(advice.deferred)
    if "completed comparison evidence" in unfinished:
        notes.append("Available assignment records do not provide both arms for an effect claim. The booking uses the independently eligible delivery evidence.")
    explanation = " ".join(dict.fromkeys(notes))
    row = make_row(case, candidates, bookings, left, explanation, options, pools, advice, analyzed, answer_sources)
    errors = _sanity_check(case, bookings, left, row)
    funded = {b.candidate.delivery_id for b in bookings}
    trace = {
        "case_id": case_id, "request": case.request, "split": case.split,
        "brief": case.brief.path, "qualification": case.brief.qualification,
        "sources": case.sources, "excluded_sources": retrieval.excluded,
        "warnings": case.warnings, "optimization": optimization,
        "creative_analysis": {"requested": advice.requested, "followup_requested": advice.followup_requested,
                              "recommendations": advice.recommendations, "proposed": advice.proposed,
                              "completed": analyzed, "deferred": advice.deferred, "phase08": advice.phase08},
 "arm_reconciliation": pools,
        "funding_options": [{"delivery_id": c.delivery_id, "restrictions": c.restrictions,
                             "funding_eligible": c.funding_eligible, "pool": c.pool} for c in options], "requirements": rules, "shared_cap": case.shared_cap,
        "support": "partial" if unfinished else "full",
        "unfinished": unfinished,
        "question_findings": questions,
        "question_sources": answer_sources,
        "unsettled_evidence": pending,
        "candidates": [{**asdict(c), "ad_id": c.ad, "delivery_id": c.delivery_id,
                        "primary_inputs": {"spend_usd": c.spend, "qualifying_outcomes": c.count},
                        "structural_eligibility": c.placement.candidate,
                        "decision": "funded" if c.delivery_id in funded else
                        ("excluded" if c.restrictions else "not selected under the objective and applicable constraints")}
                       for c in candidates],
        "bookings": [{"ad_id": b.candidate.ad, "scope_id": b.candidate.scope.scope_id,
                      "delivery_id": b.candidate.delivery_id, "amount_usd": b.amount,
                      **({"pooled_delivery_ids": b.candidate.pool.delivery_ids} if b.candidate.pool else {}),
                      "remaining_usd": b.budget_after, "scope_room_usd": b.scope_room_after,
                      "shared_room_usd": b.shared_room_after, "projection": b.projection} for b in bookings],
        "unallocated_budget_usd": left, "rationale": explanation,
        "validation": {"passed": not errors, "errors": errors, "kind": "planner_sanity"},
        "runtime_usage": {"providers": [], "models": [], "calls": 0, "input_tokens": 0, "output_tokens": 0,
                          "estimated_cost_usd": 0},
        "elapsed_seconds": round(perf_counter() - start, 6),
    }
    return Plan(row, trace)
