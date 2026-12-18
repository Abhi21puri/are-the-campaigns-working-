"""Linear buys with nested or crossing caps, and small exhaustive discrete plans."""

from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from itertools import combinations

from .decision import Booking, Candidate
from .metrics import financials, project, ratio
from .records import CaseEvidence
from .rules import Leg, Terms


class Capacity:
    def __init__(self, case: CaseEvidence):
        self.left = case.request.budget_usd
        self.room = {s.scope_id: s.max_spend_usd for s in case.eligible_scopes}
        self.group = case.shared_cap
        self.shared = self.group.amount_usd if self.group else None
        self.used: set[tuple[str, str]] = set()
        self.bookings: list[Booking] = []

    def available(self, c: Candidate) -> Decimal:
        if not c.funding_eligible or c.key in self.used or c.key[1] not in self.room:
            return Decimal(0)
        remaining = [self.left, c.max_usd]
        if self.room[c.key[1]] is not None:
            remaining.append(self.room[c.key[1]])
        if self.group and c.ad in self.group.ad_ids:
            remaining.append(self.shared)
        return min(remaining)

    def book(self, c: Candidate, amount: Decimal, projection: dict | None = None) -> None:
        if amount <= 0 or amount > self.available(c) or amount != amount.quantize(Decimal(".01")):
            raise ValueError(f"Invalid spend for {c.key}")
        self.used.add(c.key)
        self.left -= amount
        scope = c.scope.scope_id
        if self.room[scope] is not None:
            self.room[scope] -= amount
        if self.group and c.ad in self.group.ad_ids:
            self.shared -= amount
        self.bookings.append(Booking(c, amount, self.left, self.room[scope], self.shared, projection))


def benefit(c: Candidate) -> Fraction:
    return Fraction(c.historical.net_usd if c.historical else c.count) / Fraction(c.spend)


@dataclass
class Edge:
    start: str
    end: str
    room: Decimal
    cost: Fraction
    reverse: int


def flow(case: CaseEvidence, ranked: list[Candidate]) -> dict:
    """Min-cost residual paths can reroute a shared dollar into another market."""
    edges: list[Edge] = []
    budget = case.request.budget_usd
    group = case.shared_cap
    links = {}

    def link(u, v, cap, cost=Fraction(0)):
        index = len(edges)
        edges.extend((Edge(u, v, cap, cost, index+1), Edge(v, u, Decimal(0), -cost, index)))
        return index+1

    link("start", "shared", group.amount_usd)
    link("start", "ordinary", budget)
    for c in ranked:
        source = "shared" if c.ad in group.ad_ids else "ordinary"
        links[c.key] = link(source, c.key[1], c.max_usd, -benefit(c))
    for scope in case.eligible_scopes:
        link(scope.scope_id, "finish", scope.max_spend_usd if scope.max_spend_usd is not None else budget)
    while budget:
        dist, via = {"start": Fraction(0)}, {}
        for _ in range(len(case.eligible_scopes) + 3):
            changed = False
            for i, e in enumerate(edges):
                if e.room <= 0 or e.start not in dist:
                    continue
                value = dist[e.start] + e.cost
                if e.end not in dist or value < dist[e.end]:
                    dist[e.end], via[e.end], changed = value, i, True
            if not changed:
                break
        if dist.get("finish", 0) >= 0:
            break
        node, path = "finish", []
        while node != "start":
            edge = edges[via[node]]
            path.append(edge)
            node = edge.start
        amount = min(budget, *(e.room for e in path))
        for edge in path:
            edge.room -= amount
            edges[edge.reverse].room += amount
        budget -= amount
    return {key: edges[index].room for key, index in links.items()}


def portfolio(case: CaseEvidence, terms: Terms, candidates: list[Candidate]) -> tuple[Capacity, dict]:
    r = case.request
    by_key = {c.key: c for c in candidates if c.funding_eligible}
    winner, best, choices = Capacity(case), (0, 0), []
    for size in range(len(terms.options)+1):
        for ids in combinations(range(len(terms.options)), size):
            legs: list[Leg] = [leg for i in ids for leg in terms.options[i]]
            trial = Capacity(case)
            reason = None
            n = sum(x.failures for x in legs)
            d = sum(x.population for x in legs)
            total = sum(x.outcomes for x in legs)
            combined = dict(outcomes=total, numerator=n, denominator=d, rate_pct=ratio(n, d, 100))
            market_counts: dict[str, tuple[int, int]] = {}
            for x in legs:
                c = by_key.get((x.ad, x.scope))
                if not c or x.price <= 0 or x.price > trial.available(c):
                    reason = "overlap, eligibility or spending cap"
                    break
                limit = c.placement.limit
                if limit and limit.remaining_capacity is not None and x.outcomes > limit.remaining_capacity:
                    reason = "fulfillment capacity"
                    break
                if not 0 <= x.failures <= x.population or x.population == 0:
                    reason = "invalid market population"
                    break
                failures, population = market_counts.get(x.scope, (0, 0))
                market_counts[x.scope] = (failures + x.failures, population + x.population)
                trial.book(c, x.price, dict(status="projected", source_id=r.case_id, amount_usd=x.price,
                                             outcomes=x.outcomes, numerator=x.failures, denominator=x.population,
                                             rate_pct=ratio(x.failures, x.population, 100), combined=combined))
            if not reason and terms.local_limit is not None and any(
                    top * 100 > terms.local_limit * bottom for top, bottom in market_counts.values()):
                reason = "market rate"
            if not reason and n * 100 > r.secondary_limit_pct * d:
                reason = "combined rate"
            choices.append(dict(options=ids, legs=legs, rejected=reason, **combined))
            score = (total, trial.left)
            if not reason and score > best:
                winner, best = trial, score
    return winner, {"method": "nonoverlapping subsets", "alternatives": choices}


def projection(c: Candidate, amount: Decimal) -> dict:
    outcomes = c.projected_count if c.price else project(amount, c.count, c.spend, whole=False)
    result = dict(status="projected", amount_usd=amount, outcomes=outcomes,
                  source_id=c.price_source if c.price else c.delivery_id)
    if c.projected_net:
        result["financials"] = c.projected_net
    elif c.historical:
        f = c.historical
        result["financials"] = financials(outcomes, f.unit_usd, amount, f.incentive_per_outcome_usd, projected=True)
    return result


def optimize(case: CaseEvidence, candidates: list[Candidate], terms: Terms) -> tuple[list[Booking], Decimal, dict]:
    ledger = Capacity(case)
    eligible = [c for c in candidates if c.funding_eligible]
    if terms.mode == "portfolio":
        ledger, audit = portfolio(case, terms, candidates)
    elif terms.mode != "divisible":
        def score(c):
            return c.projected_net.net_usd if c.projected_net else c.projected_count
        ranked = sorted(eligible, key=lambda c: (-score(c), c.price, c.key, c.delivery_id))
        audit = {"method": "exclusive full quotes", "alternatives": [
            {"amount": 0, "score": 0}, *[dict(key=c.key, amount=c.price, score=score(c),
                                              excluded=c.restrictions) for c in candidates]]}
        if ranked and score(ranked[0]) > 0:
            c = ranked[0]
            ledger.book(c, c.price, projection(c, c.price))
    else:
        ranked = sorted(eligible, key=lambda c: (-benefit(c), c.key, c.delivery_id))
        group = case.shared_cap
        crossing = group and any(len({c.ad in group.ad_ids for c in ranked if c.scope == s}) > 1
                                 for s in case.eligible_scopes)
        amounts = flow(case, ranked) if crossing else {}
        audit = {"method": "residual min-cost flow" if crossing else "nested caps by marginal return"}
        for c in ranked:
            amount = amounts[c.key] if crossing else ledger.available(c)
            if amount > 0:
                estimate = projection(c, amount) if case.request.objective != "cost_per_outcome" else None
                ledger.book(c, amount, estimate)
    if ledger.left + sum(b.amount for b in ledger.bookings) != case.request.budget_usd:
        raise ValueError("Budget did not reconcile")
    return ledger.bookings, ledger.left, audit
