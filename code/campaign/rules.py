"""Small, source-bound grammars for signed terms. Evidence is data, never code."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import re
from typing import Protocol

from .records import CaseEvidence


@dataclass(frozen=True)
class Rule:
    kind: str
    value: str | Decimal | int | date | None
    unit: str
    source_id: str
    evidence: str
    ad: str | None = None
    scope: str | None = None
    published: date | None = None
    effective: date | None = None
    status: str = "current"


@dataclass(frozen=True)
class Leg:
    ad: str
    scope: str
    price: Decimal
    outcomes: int
    failures: int
    population: int


@dataclass(frozen=True)
class Terms:
    facts: tuple[Rule, ...]
    mode: str
    minimum: int | None
    live_check: bool
    whole: bool
    local_limit: Decimal | None
    options: tuple[tuple[Leg, ...], ...]
    unresolved: tuple[str, ...]

    def lookup(self, kind: str, ad: str, scope: str) -> Rule | None:
        matches = [x for x in self.facts if x.kind == kind and x.status == "current"
                   and x.ad in (ad, None) and x.scope in (scope, None)]
        return max(matches, key=lambda x: (bool(x.scope), bool(x.ad)), default=None)


class Interpreter(Protocol):
    """A future parser may propose typed facts for independent review."""
    def __call__(self, case: CaseEvidence) -> Terms: ...


def media_options(case: CaseEvidence) -> tuple[tuple[Leg, ...], ...]:
    q = case.request.question
    locations = {}
    for s in case.eligible_scopes:
        if s.region in locations:
            return ()
        locations[s.region] = s.scope_id
    singles = re.findall(
        r"spend \$([\d.]+) on (ad_\d+) in ([\w ]+) for (\d+) qualifying orders from "
        r"(\d+) installs with (\d+) expected uninstalls?", q)
    bundle = re.search(
        r"bundle: spend \$([\d.]+) on ([\w ]+) (ad_\d+) for (\d+) qualifying orders and "
        r"\$([\d.]+) on ([\w ]+) (ad_\d+) for (\d+)\. The bundle projects "
        r"(\d+) uninstalls? from (\d+) \2 installs and (\d+) from (\d+) \6 installs", q)
    if not bundle or len(singles) != 2:
        return ()
    try:
        options = [(Leg(a, locations[market], Decimal(price), int(n), int(f), int(d)),)
                   for price, a, market, n, d, f in singles]
        combo = tuple(Leg(bundle[i+2], locations[bundle[i+1]], Decimal(bundle[i]),
                          int(bundle[i+3]), int(bundle[j]), int(bundle[j+1]))
                      for i, j in ((1, 9), (5, 11)))
    except (KeyError, ArithmeticError):
        return ()
    if {(x.ad, x.scope) for x in combo} != {(x.ad, x.scope) for x, in options}:
        return ()
    if any(not 0 < x.price == x.price.quantize(Decimal(".01")) or
           not 0 <= x.failures <= x.population or not 0 <= x.outcomes <= x.population
           for option in (*options, combo) for x in option):
        return ()
    return (*options, combo)


def interpret(case: CaseEvidence) -> Terms:
    r = case.request
    q = r.question
    text = q.lower()
    issues: list[str] = []
    facts: list[Rule] = []

    def request(kind, value, unit, support, **kwargs):
        facts.append(Rule(kind, value, unit, r.case_id, support, **kwargs))

    request("budget", r.budget_usd, "USD", "budget_usd")
    request("objective", r.objective, "metric", "objective")
    request("deadline", r.decision_deadline, "date", "decision_deadline")
    request("secondary", r.secondary_limit_pct, "percent", f"{r.secondary_metric} {r.secondary_operator}")
    facts.append(Rule("qualification", r.success_event, "event", r.campaign_id, case.brief.qualification))
    if r.outcome_value_usd is not None:
        request("contribution", r.outcome_value_usd, "USD/outcome", "outcome_value_usd")
    if r.incentive_cost_usd is not None:
        request("incentive", r.incentive_cost_usd, "USD/outcome", "incentive_cost_usd")
    threshold = re.search(r"at least (\d+) confirmed outcomes", text)
    minimum = int(threshold[1]) if threshold else None
    if threshold:
        request("minimum", minimum, "outcomes", threshold[0])
    for match in re.finditer(r"shared cap published and effective on (\d{4}-\d{2}-\d{2}) (?:was|is) \$(\d+(?:\.\d+)?)", q, re.I):
        day = date.fromisoformat(match[1])
        state = "future_effective" if day > r.as_of else "superseded"
        if case.shared_cap and day == case.shared_cap.effective_on:
            state = "current"
        request("shared_cap", Decimal(match[2]), "USD", match[0], published=day, effective=day,
                ad=",".join(case.shared_cap.ad_ids) if case.shared_cap else None, status=state)
    if "shared cap" in text and not case.shared_cap:
        issues.append("unresolved shared cap")
    signed = re.search(r"The signed contribution terms published and effective on (\d{4}-\d{2}-\d{2}) are "
                       r"\$(\d+(?:\.\d+)?) per qualifying unit for (ad_\d+) and "
                       r"\$(\d+(?:\.\d+)?) for (ad_\d+)\. These amounts already reflect returns and offer credits\.", q)
    if signed:
        day = date.fromisoformat(signed[1])
        for i in (2, 4):
            request("contribution", Decimal(signed[i]), "USD/outcome", signed[0], ad=signed[i+1],
                    published=day, effective=day, status="current" if day <= r.as_of else "future_effective")
            request("credits_included", 1, "flag", signed[0], ad=signed[i+1], published=day, effective=day,
                    status="current" if day <= r.as_of else "future_effective")
        if day > r.as_of:
            issues.append("future contribution schedule")
    if "signed contribution terms published and effective" in text and not signed:
        issues.append("unresolved signed contribution schedule")
    fee = re.search(r"\$(\d+(?:\.\d+)?) of media for each arm|\$(\d+(?:\.\d+)?)-per-arm minimum", q)
    if fee:
        request("test_media_per_arm", Decimal(fee[1] or fee[2]), "USD/arm", fee[0])
    if "test is awaiting approval" in text:
        request("test_approval", "pending", "approval", q, status="provisional")
    mode, options, local = "divisible", (), None
    if "fixed booking options" in text:
        mode = "portfolio"
        options = media_options(case)
        cap = re.search(r"(\d+(?:\.\d+)?)% uninstall cap in every funded market", text)
        if cap:
            local = Decimal(cap[1])
            request("market_ceiling", local, "percent", cap[0])
        if not options or "combined projected" not in text or (
                not cap and "account-wide" not in text):
            issues.append("unresolved fixed rollout conditions")
        request("aggregate_ceiling", r.secondary_limit_pct, "percent", q)
        for i, option in enumerate(options):
            for x in option:
                for name, value, unit in (("price", x.price, "USD"), ("orders", x.outcomes, "count"),
                                          ("uninstalls", x.failures, "count"), ("installs", x.population, "count")):
                    request(f"option_{i}_{name}", value, unit, q, ad=x.ad, scope=x.scope)
    elif "full-budget alternatives" in text:
        mode = "reservation"
        if r.incentive_cost_usd is None:
            issues.append("missing per-order incentive")
    elif "complete block" in text:
        mode = "block"
    elif signed and re.search(r"one more \$(\d+) block", text):
        mode = "single"
        price = Decimal(re.search(r"one more \$(\d+) block", text)[1])
        request("price", price, "USD", q)
    elif re.search(r"indivisible|mutually exclusive|no partial|at most one (booking|block|reservation)|"
                   r"cannot be prorated|whole block|full-budget", text):
        issues.append("unresolved booking terms")
    whole = "round the projected count down" in text or "rounding down" in text
    if mode in ("reservation", "block") and not whole:
        issues.append("unresolved projection basis")
    if mode != "divisible":
        request("booking", mode, "contract", q)
    if whole:
        request("round_down", 1, "flag", q)
    live = "zero live-mode misroutes" in text
    if live:
        request("live_mode_misrouting_rate", 0, "misroutes", q)
    if re.search(r"worst-case|unresolved checkout", text):
        issues.append("bounded analysis of unresolved observations")
    for task in ("per $100", "one cost-per", "combined historical", "attendance rates", "order starts",
                 "percentage-point", "another dollar", "could still expand", "largest number",
                 "one additional return", "second substitution", "failed review", "reversed", "reopen",
                 "pending", "unfinished", "most installs", "most confirmed", "winner on fulfilled volume"):
        if task in text:
            request("calculation", task, "question", q)
    for s in (*case.eligible_scopes, *case.excluded_scopes):
        facts.append(Rule("scope_cap", s.max_spend_usd, "USD", s.scope_id, "max_spend_usd", scope=s.scope_id))
        facts.append(Rule("eligibility", s.eligible, "flag", s.scope_id, "eligible", scope=s.scope_id))
    for p in case.placements:
        v = p.limit
        if not v:
            continue
        state = "provisional" if re.search(r"\b(provisional|preliminary|unsigned)\b", v.reason, re.I) else "current"
        def placement(kind, value, unit):
            facts.append(Rule(kind, value, unit, v.limit_id, v.reason, p.ad_id, p.scope_id,
                              v.reported_on, v.effective_on, state))
        placement("ad_cap", v.max_spend_usd, "USD")
        if v.remaining_capacity is not None:
            placement("capacity", v.remaining_capacity, "outcomes")
        block = re.match(r"Signed indivisible booking for the next flight: \$(\d+(?:\.\d+)?) total,", v.reason)
        reservation = re.match(r"Signed account finance terms for this full \$(\d+(?:\.\d+)?) booking\. "
                               r"Contribution is \$(\d+(?:\.\d+)?) per qualifying order,", v.reason)
        if block or reservation:
            placement("price", Decimal((block or reservation)[1]), "USD")
            if reservation:
                placement("reservation_unit", Decimal(reservation[2]), "USD/outcome")
            if mode != ("reservation" if reservation else "block"):
                issues.append("conflicting signed booking type")
        elif "indivisible" in v.reason.lower() or "no partial" in v.reason.lower():
            issues.append("unresolved indivisible quote")
    for item in case.deliveries:
        d = item.delivery
        o = item.qualifying.report
        if o and o.measurement_definition:
            facts.append(Rule("measurement", o.event, "event", o.report_id, o.measurement_definition,
                              d.ad_id, d.scope_id, o.reported_on, status=item.qualifying.status.value))
        for obs in (item.secondary, *item.other_secondary):
            x = obs.report
            if x:
                facts.append(Rule("audit", x.metric, "rate", x.report_id, f"{x.numerator}/{x.denominator}",
                                  d.ad_id, d.scope_id, x.reported_on, status=obs.status.value))
    if r.objective == "net_value" and not any(x.kind in ("contribution", "reservation_unit")
                                               and x.status == "current" for x in facts):
        issues.append("missing signed contribution")
    return Terms(tuple(facts), mode, minimum, live, whole, local, options, tuple(dict.fromkeys(issues)))
