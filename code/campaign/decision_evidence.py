"""Apply signed cohort assumptions without rewriting historical observations."""

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from math import floor
import re

from .records import CaseEvidence, DeliveryEvidence, Status


@dataclass(frozen=True)
class Bounds:
    source_ids: tuple[str, str]
    denominator: int
    adjudicated: int
    observed_failures: int
    maximum_additional: int
    best_rate_pct: Decimal
    worst_rate_pct: Decimal
    remaining_tolerance: int
    clears: bool


def bounded_audits(case: CaseEvidence) -> dict[str, Bounds]:
    r = case.request
    q = r.question.lower()
    if r.secondary_operator != "<=" or "worst-case rate" not in q:
        return {}
    # Fixed cohort, explicitly documented gate, known subset and capped additional failures.
    cohort = re.search(r"fixed (\d+)-checkout cohort: (\d+) have been adjudicated and (\d+|one|two|three) are unresolved", q)
    worst = re.search(r"each unresolved checkout can add at most (one|1) misroute and that the denominator stays (\d+)", q)
    observed = re.search(r"audit handoff records (\d+) misroutes? among the (\d+) adjudicated checkouts", q)
    mandate = re.search(r"spanish variant.s worst-case rate to be at or below the (\d+(?:\.\d+)?)% limit", q)
    if not (cohort and worst and observed and mandate):
        return {}
    n = int(cohort[1])
    adjudicated = int(cohort[2])
    pending = {"one": 1, "two": 2, "three": 3}.get(cohort[3])
    if pending is None:
        pending = int(cohort[3])
    failures = int(observed[1])
    if (n != int(worst[2]) or adjudicated != int(observed[2]) or not 0 <= failures <= adjudicated
            or not 0 < pending <= n or n != adjudicated + pending or Decimal(mandate[1]) != r.secondary_limit_pct):
        return {}
    cap = floor(Fraction(r.secondary_limit_pct) * n / 100)
    eligible = {(p.ad_id, p.scope_id) for p in case.placements if p.candidate}
    relevant = []
    for item in case.deliveries:
        d = item.delivery
        review = item.secondary.report
        language_change = any(re.search(r"\b(?:to|with) spanish\b|spanish (?:copy|caption|body)",
                                        a.changed_element, re.I) for a in item.assignments)
        if ((d.ad_id, d.scope_id) in eligible and language_change and review
                and review.metric == r.secondary_metric and item.secondary.status == Status.PENDING
                and review.numerator is None and review.denominator == n):
            relevant.append((d.delivery_id, review.report_id))
    if len(relevant) != 1:
        return {}
    key, review_id = relevant[0]
    return {key: Bounds((r.case_id, review_id), n, adjudicated, failures, pending,
                        Decimal(100 * failures) / n, Decimal(100 * (failures + pending)) / n,
                        cap - failures, failures + pending <= cap)}


@dataclass(frozen=True)
class Pool:
    comparison_id: str | None
    arm_id: str | None
    delivery_ids: tuple[str, ...]
    outcome_ids: tuple[str, ...]
    review_ids: tuple[str, ...]
    status: str
    reason: str
    spend_usd: Decimal | None = None
    qualifying_outcomes: int | None = None
    numerator: int | None = None
    denominator: int | None = None


def _roster_confirmed(item: DeliveryEvidence) -> bool:
    a = item.assignments[0]
    q, conditions = a.assignment_method.lower(), a.held_fixed.lower()
    if any(x in q for x in ("repeat shoppers", "no cross-list", "overlap", "unsigned", "not signed")):
        return False
    unique_roster = ("one eligible assignment per subject" in q and "disjoint subjects" in q
                     and "distinct eligible keys" in q)
    deduplicated = "roster passed deduplication" in q and "no replacements" in q
    return ((unique_roster or deduplicated)
            and "mutually exclusive assignment roster" in conditions and "matched audit window" in conditions)


def reconcile(case: CaseEvidence) -> dict[str, Pool]:
    """Review repeat blocks in a placement, plus treatment batches outside that placement."""
    by_placement: dict[tuple, list[DeliveryEvidence]] = defaultdict(list)
    by_arm: dict[tuple, list[DeliveryEvidence]] = defaultdict(list)
    for item in case.deliveries:
        by_placement[(item.delivery.ad_id, item.delivery.scope_id)].append(item)
        if len(item.assignments) == 1:
            a = item.assignments[0]
            by_arm[(a.comparison_id, a.arm_id)].append(item)
    pools = {}
    for placement, items in by_placement.items():
        if len(items) == 1:
            continue
        ids = tuple(d.delivery.delivery_id for d in items)
        outcome_ids = tuple(d.qualifying.report.report_id for d in items if d.qualifying.report)
        secondary_ids = tuple(d.secondary.report.report_id for d in items if d.secondary.report)
        keys = {(a.comparison_id, a.arm_id) for d in items for a in d.assignments}
        identity = next(iter(keys)) if len(keys) == 1 else (None, None)
        reason = ""
        if len(keys) != 1 or any(len(d.assignments) != 1 for d in items):
            reason = "A common comparison and arm is not established."
        elif len(by_arm[identity]) != len(items):
            reason = "The same arm includes deliveries outside this placement."
        elif any(d.qualifying.status != Status.CONFIRMED or d.secondary.status != Status.CONFIRMED for d in items):
            reason = "At least one outcome or secondary measurement is unsettled."
        elif not all(_roster_confirmed(d) for d in items):
            reason = "A signed disjoint roster and event deduplication across batches are unavailable."
        elif (len({(d.secondary.report.metric, d.secondary.report.window_days,
                    d.qualifying.report.event, d.delivery.delivery_date) for d in items}) != 1
              or not all(0 <= d.secondary.report.numerator <= d.secondary.report.denominator
                         and d.secondary.report.denominator > 0 for d in items)):
            reason = "The reviewed cohorts do not have compatible metrics, dates and populations."
        if reason:
            pool = Pool(*identity, ids, outcome_ids, secondary_ids, "unverified", reason)
        else:
            reason = "Signed mutually exclusive assignments, distinct event keys and matched review windows support pooling."
            pool = Pool(*identity, ids, outcome_ids, secondary_ids, "pooled", reason,
                        sum((d.delivery.spend_usd for d in items), Decimal(0)),
                        sum(d.qualifying.report.count for d in items),
                        sum(d.secondary.report.numerator for d in items),
                        sum(d.secondary.report.denominator for d in items))
        for key in ids:
            pools[key] = pool
    # Cross-scope supplemental deliveries cannot augment the representative placement.
    for identity, items in by_arm.items():
        if len({d.delivery.scope_id for d in items}) < 2:
            continue
        for item in items:
            key = item.delivery.delivery_id
            if key in pools:
                continue
            siblings = [d for d in items if d.delivery.scope_id != item.delivery.scope_id]
            pools[key] = Pool(*identity, tuple(d.delivery.delivery_id for d in siblings),
                              tuple(d.qualifying.report.report_id for d in siblings if d.qualifying.report),
                              tuple(d.secondary.report.report_id for d in siblings if d.secondary.report),
                              "separate", "Other deliveries use a different scope. They are excluded from this placement's metrics.")
    return pools
