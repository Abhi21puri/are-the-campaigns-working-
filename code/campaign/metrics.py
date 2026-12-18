"""Pure metric calculations. Monetary inputs stay decimal through allocation."""

from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from math import ceil, floor
from typing import Iterable

from .records import Observation, Secondary, Status


def ratio(numerator: int | Decimal | None, denominator: int | Decimal | None,
          scale: int = 1) -> Decimal | None:
    if numerator is None or denominator is None or denominator <= 0:
        return None
    return Decimal(numerator) * scale / Decimal(denominator)


def cost_per_outcome(spend: Decimal, outcomes: int | None) -> Decimal | None:
    return ratio(spend, outcomes)


def ctr(clicks: int, impressions: int) -> Decimal | None:
    return ratio(clicks, impressions, 100)


def conversion_rate(outcomes: int | None, funnel_count: int | None) -> Decimal | None:
    return ratio(outcomes, funnel_count, 100)


def outcomes_per_100_usd(outcomes: int | None, spend: Decimal) -> Decimal | None:
    return ratio(outcomes, spend, 100)


def net_value(outcomes: int | None, unit_value: Decimal | None, spend: Decimal,
              incentive: Decimal = Decimal(0)) -> Decimal | None:
    """Use only when the unit contribution basis is documented."""
    if outcomes is None or unit_value is None:
        return None
    return outcomes * (unit_value - incentive) - spend


def margin(rate: Decimal | None, operator: str, limit: Decimal) -> Decimal | None:
    if operator not in {"<=", ">="}:
        raise ValueError(f"Unknown limit operator {operator}")
    if rate is None:
        return None
    return limit - rate if operator == "<=" else rate - limit


@dataclass(frozen=True)
class Metric:
    name: str
    value: Decimal | int | None
    unit: str
    status: Status
    source_ids: tuple[str, ...]


@dataclass(frozen=True)
class Review(Metric):
    numerator: int | None
    denominator: int | None
    operator: str
    limit: Decimal
    meets_limit: bool | None
    margin_pp: Decimal | None


def secondary_metric(observation: Observation, name: str, operator: str, limit: Decimal) -> Review:
    row = observation.report
    if row is not None and (not isinstance(row, Secondary) or row.metric != name):
        raise ValueError("Secondary metric does not match the requested population")
    n, d = (row.numerator, row.denominator) if row else (None, None)
    status = observation.status if row else Status.UNAVAILABLE
    if (d is None or d <= 0 or (n is None and status == Status.CONFIRMED)
            or (n is not None and not 0 <= n <= d)):
        status = Status.UNAVAILABLE
    rate = None if status in (Status.PENDING, Status.UNAVAILABLE) else ratio(n, d, 100)
    distance = margin(rate, operator, limit)
    passes = None
    if status == Status.CONFIRMED and rate is not None:
        # Compare the original counts, never the rounded presentation value.
        exact = Fraction(100 * n, d)
        passes = exact <= limit if operator == "<=" else exact >= limit
    return Review(name, rate, "percent", status, (row.report_id,) if row else (),
                  n, d, operator, limit, passes, distance)


def primary_metric(objective: str, spend: Decimal, observed: Observation, delivery_id: str,
                   unit_value: Decimal | None, incentive: Decimal | None) -> Metric:
    row = observed.report
    sources = (delivery_id, row.report_id) if row else (delivery_id,)
    status = observed.status if row else Status.UNAVAILABLE
    unit = "count" if objective == "max_confirmed_outcomes" else "USD"
    if status != Status.CONFIRMED:
        return Metric(objective, None, unit, status, sources)
    if objective == "cost_per_outcome":
        value = cost_per_outcome(spend, row.count)
    elif objective == "max_confirmed_outcomes":
        value = row.count
    elif objective == "net_value":
        value = net_value(row.count, unit_value, spend, incentive or Decimal(0))
    else:
        raise ValueError(f"Unknown objective {objective}")
    return Metric(objective, value, unit, status if value is not None else Status.UNAVAILABLE,
                  sources)


def combined_counts(rows: Iterable[tuple[str, int | Decimal, int]]) -> tuple[Decimal, int]:
    """Sum compatible, explicitly chosen cohorts. Refuse repeated delivery IDs."""
    numerator = Decimal(0)
    denominator = 0
    seen = set()
    for key, top, bottom in rows:
        if key in seen:
            raise ValueError(f"Duplicated cohort {key}")
        seen.add(key)
        numerator += top
        denominator += bottom
    return numerator, denominator


@dataclass(frozen=True)
class Financials:
    status: Status
    outcomes: int | Decimal
    unit_usd: Decimal
    incentive_per_outcome_usd: Decimal
    spend_usd: Decimal
    gross_usd: Decimal
    incentives_usd: Decimal
    net_usd: Decimal
    net_per_dollar: Decimal | None
    net_after_one_reversal_usd: Decimal | None


def financials(count: int | Decimal | None, unit: Decimal | None, spend: Decimal,
               incentive: Decimal = Decimal(0), *, projected: bool = False) -> Financials | None:
    if count is None or unit is None:
        return None
    if any(not Decimal(x).is_finite() or x < 0 for x in (count, unit, spend, incentive)):
        raise ValueError("Invalid financial input")
    gross, deductions = count * unit, count * incentive
    net = gross - deductions - spend
    reversed_net = net - unit + incentive if count and not projected else None
    return Financials(Status.PROJECTED if projected else Status.CONFIRMED, count, unit, incentive,
                      spend, gross, deductions, net, ratio(net, spend), reversed_net)


def project(amount: Decimal, count: int | None, spend: Decimal, *, whole: bool) -> int | Decimal | None:
    if not amount.is_finite() or not spend.is_finite() or amount < 0 or spend < 0:
        raise ValueError("Invalid projection inputs")
    if count is None or spend == 0:
        return None
    if count < 0:
        raise ValueError("Invalid qualifying count")
    value = Fraction(amount) * count / Fraction(spend)
    return floor(value) if whole else Decimal(value.numerator) / value.denominator


def safety(review: Review) -> dict:
    if review.status != Status.CONFIRMED or review.meets_limit is None:
        return {}
    n, d = review.numerator, review.denominator
    ceiling = review.operator == "<="
    threshold = Fraction(review.limit) * d / 100
    bound = floor(threshold) if ceiling else ceil(threshold)
    result = {"max_failures" if ceiling else "min_successes": bound,
              "count_margin": bound - n if ceiling else n - bound}
    adverse = n + (1 if ceiling else -1)
    if 0 <= adverse <= d:
        result.update(adverse_count=adverse, adverse_pct=ratio(adverse, d, 100),
                      adverse_passes=adverse <= bound if ceiling else adverse >= bound)
    return result
