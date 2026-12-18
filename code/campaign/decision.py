"""Assess placement evidence and book eligible placements in exact cents."""

from dataclasses import dataclass, replace
from decimal import Decimal
from fractions import Fraction
from math import floor
import re

from .config import Config
from .creative_clearance import Clearance, review_creative
from .decision_evidence import Bounds, Pool, bounded_audits, reconcile
from .metrics import Financials, Metric, Review, financials, margin, primary_metric, project, ratio, secondary_metric
from .records import CaseEvidence, DeliveryEvidence, Placement, Scope, Status
from .rules import Terms, interpret


def attribution_hours(definition: str) -> int:
    """The release describes whole-day windows and one sequential install/order window."""
    durations = re.findall(r"within (seven|\d+) (days?|hours?)\b", definition.casefold())
    hours = [(7 if value == "seven" else int(value)) * (24 if unit.startswith("day") else 1)
             for value, unit in durations]
    if "of that install" in definition.casefold():
        return sum(hours)
    return max(hours, default=0)


@dataclass(frozen=True)
class Requirements:
    advanced: tuple[str, ...]
    creative: bool
    comparison: bool
    minimum: int | None
    other: tuple[str, ...]
    terms: Terms

    @property
    def incomplete(self) -> tuple[str, ...]:
        return (*self.advanced, *(("creative review",) if self.creative else ()),
                *(("A/B analysis",) if self.comparison else ()), *self.other)


def requirements(case: CaseEvidence) -> Requirements:
    r = case.request
    text = r.question.casefold()
    terms_used = interpret(case)
    advanced, other = list(terms_used.unresolved), []
    if bounded_audits(case):
        advanced = [issue for issue in advanced if issue != "bounded analysis of unresolved observations"]
    if any(p.status == "unverified" for p in reconcile(case).values()):
        other.append("unverified delivery pooling")
    creative = bool(re.search(
        r"opening.shot|actual copy|wording on the live ads|testable sentence|framing|peer creative|"
        r"opening edit|copy experiment|controlled test|creative (?:edit|test|review|comparison)|artwork|supplied caption|"
        r"translation|what can go live|propose one follow-up|which image|video playback", text))
    comparison = any(x.assignments for x in case.deliveries) or bool(re.search(
        r"a/b|follow-up|experiment|future test|testable sentence|delivery-message test|"
        r"test slot|separate test|test is awaiting|test for|switching the copy", text))
    return Requirements(tuple(advanced), creative, comparison, terms_used.minimum, tuple(other), terms_used)


@dataclass(frozen=True)
class Candidate:
    campaign_id: str
    scope: Scope
    placement: Placement
    evidence: DeliveryEvidence
    primary: Metric
    secondary: Review
    restrictions: tuple[str, ...]
    max_usd: Decimal
    funding_eligible: bool
    historical: Financials | None = None
    price: Decimal | None = None
    projected_count: Decimal | int | None = None
    projected_net: Financials | None = None
    finance_source: str | None = None
    audit: Review | None = None
    price_source: str | None = None
    clearance: Clearance | None = None
    bounds: Bounds | None = None
    pool: Pool | None = None

    @property
    def ad(self) -> str:
        return self.placement.ad_id

    @property
    def key(self) -> tuple[str, str]:
        return self.ad, self.scope.scope_id

    @property
    def delivery_id(self) -> str:
        return self.evidence.delivery.delivery_id

    @property
    def spend(self) -> Decimal:
        return self.pool.spend_usd if self.pool and self.pool.status == "pooled" else self.evidence.delivery.spend_usd

    @property
    def count(self) -> int | None:
        if self.pool and self.pool.status == "pooled":
            return self.pool.qualifying_outcomes
        row = self.evidence.qualifying.report
        return row.count if row else None


@dataclass(frozen=True)
class Booking:
    candidate: Candidate
    amount: Decimal
    budget_after: Decimal
    scope_room_after: Decimal | None
    shared_room_after: Decimal | None
    projection: dict | None = None


def assess(case: CaseEvidence, rules: Requirements, config: Config | None = None) -> list[Candidate]:
    r = case.request
    if case.brief.campaign_id != r.campaign_id or not case.brief.qualification:
        raise ValueError(f"{r.case_id}: missing matching campaign qualification")
    config = config or Config()
    bounds_by_delivery = bounded_audits(case)
    hours = attribution_hours(case.brief.qualification)
    scopes = {s.scope_id: s for s in (*case.eligible_scopes, *case.excluded_scopes)}
    places = {(p.ad_id, p.scope_id): p for p in case.placements}
    candidates = []
    for item in case.deliveries:
        d = item.delivery
        s = scopes[d.scope_id]
        p = places[d.ad_id, d.scope_id]
        qualifying = item.qualifying
        if (qualifying.status == Status.CONFIRMED and
                (r.as_of - d.delivery_date).days * 24 < hours):
            qualifying = replace(qualifying, status=Status.PARTIAL, reason="attribution_window_open")
            item = replace(item, qualifying=qualifying)
        terms = rules.terms
        reservation = terms.mode == "reservation"
        fixed = terms.mode in ("reservation", "block", "single")
        signed_rollout = terms.mode == "portfolio"

        def lookup(kind):
            return terms.lookup(kind, d.ad_id, d.scope_id)
        value = lookup("reservation_unit" if reservation else "contribution")
        unit = value.value if value else None
        incentive = Decimal(0) if lookup("credits_included") else r.incentive_cost_usd or Decimal(0)
        price_rule = lookup("price")
        price = price_rule.value if price_rule else None
        primary = primary_metric(r.objective, d.spend_usd, qualifying, d.delivery_id,
                                 None if reservation else unit, incentive)
        review = secondary_metric(item.secondary, r.secondary_metric, r.secondary_operator,
                                  r.secondary_limit_pct)
        reasons = list(p.exclusions)
        clearance = review_creative(case, item, p, config)
        if clearance and clearance.status != "passed":
            reasons.append("creative_" + clearance.status)
        bounds = bounds_by_delivery.get(d.delivery_id)
        observed = item.qualifying.report
        count = observed.count if observed else None
        if not signed_rollout and (not d.spend_usd.is_finite() or d.spend_usd <= 0):
            reasons.append("undefined_efficiency")
        known = count if qualifying.status == Status.CONFIRMED else None
        historical = financials(known, unit, d.spend_usd, incentive) if not reservation else None
        projected_count = project(price, known, d.spend_usd, whole=terms.whole) if price else None
        projected_net = financials(projected_count, unit, price, incentive, projected=True) if price else None
        if fixed and (not price or (reservation and price != r.budget_usd)):
            reasons.append("missing_or_incompatible_quote")
        if fixed and not projected_count:
            reasons.append("no_projected_outcomes")
        if r.objective == "net_value":
            basis = projected_net if fixed else historical
            if not basis or basis.net_usd <= 0:
                reasons.append("no_positive_net_value")
        audit = None
        if terms.live_check:
            observation = next((x for x in item.other_secondary
                                if x.report.metric == "live_mode_misrouting_rate"), None)
            if observation:
                audit = secondary_metric(observation, observation.report.metric, "<=", Decimal(0))
            if not audit or audit.meets_limit is not True:
                reasons.append("live_mode_review_not_clear")
        for fact in (observed, item.secondary.report):
            if fact and (fact.delivery_id != d.delivery_id or
                         not d.delivery_date <= fact.reported_on <= r.as_of):
                raise ValueError(f"Incompatible report {fact.report_id} for {d.delivery_id}")
        if observed and (observed.event != r.success_event or observed.stage != "outcome"):
            raise ValueError(f"Wrong outcome on {d.delivery_id}")
        if not signed_rollout:
            if item.qualifying.status != Status.CONFIRMED:
                reasons.append("qualifying_" + item.qualifying.status)
            elif count == 0:
                reasons.append("zero_qualifying_outcomes")
            elif primary.value is None and not reservation:
                reasons.append("undefined_primary")
        if rules.minimum and (known is None or known < rules.minimum):
            reasons.append("below_minimum_evidence")
        if bounds is not None:
            if not bounds.clears:
                reasons.append("bounded_secondary_failed")
        elif terms.mode != "portfolio" and review.meets_limit is not True:
            reasons.append("secondary_failed" if review.meets_limit is False else "secondary_" + review.status)
        caps = [r.budget_usd]
        if s.max_spend_usd is not None:
            caps.append(s.max_spend_usd)
        if p.limit:
            if re.search(r"\b(?:preliminary|provisional|unsigned)\b|^next booking proposal", p.limit.reason, re.I):
                reasons.append("approval_not_final")
            if p.limit.max_spend_usd is not None:
                caps.append(p.limit.max_spend_usd)
            if p.limit.remaining_capacity is not None and fixed and projected_count is not None:
                if projected_count > p.limit.remaining_capacity:
                    reasons.append("insufficient_capacity")
            elif p.limit.remaining_capacity is not None and count and count > 0 and terms.mode != "portfolio":
                # Bound expected volume using historical cost, never round the cap up.
                cap_in_cents = 100 * p.limit.remaining_capacity * Fraction(d.spend_usd) / count
                caps.append(Decimal(floor(cap_in_cents)).scaleb(-2))
        if case.shared_cap and d.ad_id in case.shared_cap.ad_ids:
            caps.append(case.shared_cap.amount_usd)
        if min(caps) <= 0:
            reasons.append("no_spend_room")
        if fixed and price and price > min(caps):
            reasons.append("block_exceeds_room")
        if terms.mode == "portfolio" and not any((d.ad_id, d.scope_id) == (x.ad, x.scope)
                                                for option in terms.options for x in option):
            reasons.append("outside_signed_options")
        reasons.extend(rules.advanced)
        candidates.append(Candidate(r.campaign_id, s, p, item, primary, review, tuple(reasons),
                                    min(caps), not reasons, historical, price, projected_count,
                                    projected_net, value.source_id if value else None, audit,
                                    price_rule.source_id if price_rule else None, clearance, bounds))
    return candidates


def funding_options(case: CaseEvidence, candidates: list[Candidate], rules: Requirements,
                    pools: dict[str, Pool]) -> list[Candidate]:
    """Retain raw cohorts for reporting and use one option per verified arm/placement."""
    updated = []
    by_id = {c.delivery_id: c for c in candidates}
    r = case.request
    for c in candidates:
        pool = pools.get(c.delivery_id)
        if not pool or pool.status == "separate":
            updated.append(c)
            continue
        if pool.status != "pooled" or r.objective != "cost_per_outcome" or rules.terms.mode != "divisible":
            updated.append(replace(c, funding_eligible=False, restrictions=(*c.restrictions, "pooling_unverified")))
            continue
        if c.delivery_id != pool.delivery_ids[0]:
            continue
        parts = [by_id[key] for key in pool.delivery_ids]
        reasons = {reason for part in parts for reason in part.restrictions
                   if reason not in {"secondary_failed", "below_minimum_evidence", "no_spend_room"}}
        n, den = pool.numerator, pool.denominator
        signed_limit = r.secondary_limit_pct
        passed = 100*n <= signed_limit*den if r.secondary_operator == "<=" else 100*n >= signed_limit*den
        rate = ratio(n, den, 100)
        if not passed:
            reasons.add("secondary_failed")
        if rules.minimum and pool.qualifying_outcomes < rules.minimum:
            reasons.add("below_minimum_evidence")
        caps = [r.budget_usd]
        if c.scope.max_spend_usd is not None:
            caps.append(c.scope.max_spend_usd)
        if c.placement.limit:
            limit = c.placement.limit
            if limit.max_spend_usd is not None:
                caps.append(limit.max_spend_usd)
            if limit.remaining_capacity is not None:
                amount = 100 * limit.remaining_capacity * Fraction(pool.spend_usd) / pool.qualifying_outcomes
                caps.append(Decimal(floor(amount)).scaleb(-2))
        if case.shared_cap and c.ad in case.shared_cap.ad_ids:
            caps.append(case.shared_cap.amount_usd)
        if min(caps) <= 0:
            reasons.add("no_spend_room")
        primary = Metric(r.objective, ratio(pool.spend_usd, pool.qualifying_outcomes), "USD",
                         Status.CONFIRMED, (*pool.delivery_ids, *pool.outcome_ids, pool.comparison_id))
        review = Review(r.secondary_metric, rate, "percent", Status.CONFIRMED, pool.review_ids,
                        n, den, r.secondary_operator, signed_limit, passed,
                        margin(rate, r.secondary_operator, signed_limit))
        updated.append(replace(c, pool=pool, primary=primary, secondary=review, max_usd=min(caps),
                               restrictions=tuple(sorted(reasons)), funding_eligible=not reasons))
    return updated


def allocate(case: CaseEvidence, candidates: list[Candidate]) -> tuple[list[Booking], Decimal]:
    from .optimization import optimize
    rules = requirements(case)
    bookings, left, _ = optimize(case, funding_options(case, candidates, rules, reconcile(case)), rules.terms)
    return bookings, left
