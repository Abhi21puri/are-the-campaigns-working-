"""Parse current experiment terms and assess price, per-arm capacity and settlement."""

from calendar import month_name
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
import re

from .records import CaseEvidence

_WORDS = dict(zip("zero one two three four five six seven eight nine ten".split(), range(11), strict=True))
_NUMBER = r"\d+|" + "|".join(_WORDS)
_MONTHS = {month_name[k].lower(): k for k in range(1, 13)}
_DATE = r"\d{4}-\d{2}-\d{2}|(?:" + "|".join(_MONTHS) + r") \d{1,2}(?:, \d{4})?"
_MONEY = r"\$(\d+(?:\.\d{1,2})?)"
_CURRENT = re.compile(r"\b(?:provisional|preliminary|unsigned)\b|^next booking proposal", re.I)


def _date(match: str, year: int) -> date:
    if match[0].isdigit():
        return date.fromisoformat(match)
    month, day, *explicit_year = match.replace(",", "").lower().split()
    return date(int(explicit_year[0]) if explicit_year else year, _MONTHS[month], int(day))


def _amount(pattern: str, text: str) -> Decimal | None:
    match = re.search(pattern, text, re.I)
    return Decimal(match[1]) if match else None


def _first_int(patterns: tuple[str, ...], text: str) -> int | None:
    for pattern in patterns:
        match = re.search(pattern, text, re.I)
        if match:
            return int(match[1])
    return None


def _named_date(pattern: str, text: str, year: int) -> date | None:
    match = re.search(pattern, text, re.I)
    return _date(match[1], year) if match else None


@dataclass(frozen=True)
class Quote:
    name: str
    source_id: str
    price_usd: Decimal | None
    price_basis: str | None
    one_time_fee_usd: Decimal | None
    minimum_per_arm: int | None = None
    eligible_per_arm: int | None = None
    daily_per_arm: int | None = None
    start_date: date | None = None
    review_days: int | None = None
    day_zero: bool = False


@dataclass(frozen=True)
class Experiment:
    deadline: date | None
    timing_required: bool
    quotes: tuple[Quote, ...]


def _quote(name: str, source: str, text: str, start: date | None = None,
           delay: int | None = None, day_zero: bool = False) -> Quote:
    unit_price = _amount(_MONEY + r"\s+(?:of media\s+)?(?:for each|per|for every)\s+arm", text)
    if unit_price is None:
        unit_price = _amount(_MONEY + r"-per-arm minimum", text)
    total = _amount(r"(?:costs|quote(?:d)?(?: at)?)\s+" + _MONEY + r"\s+total", text)
    setup = _amount(r"(?:setup(?: fee)?(?: is| of| costs)?\s+)" + _MONEY + r"\s+once", text)
    if setup is None:
        setup = _amount(r"one-time\s+" + _MONEY + r"\s+setup fee", text)
    if not any((unit_price is not None, total is not None)):
        price, basis = None, None
    elif total is not None:
        price, basis = total, "whole_experiment"
    else:
        price, basis = unit_price, "per_arm"
    if setup is None and (price is not None and (
            total is not None or "no setup charge" in text.lower()
            or "setup" not in text.lower() and "fee" not in text.lower())):
        setup = Decimal(0)
    minimum = _first_int((r"each arm must book (\d+) distinct eligible",
                          r"slot takes (\d+) unique eligible",
                          r"needs (\d+) (?:assigned users )?per arm"), text)
    eligible = _first_int((r"(\d+) available per arm(?: in total)?(?!\s+(?:each|per) day)",
                           r"(\d+) approved unique users per arm in total"), text)
    daily = _first_int((r"(\d+) assigned per arm per day",
                        r"assign (\d+) per arm each day",
                        r"deliver(?:s)? (\d+) per arm per day"), text)
    return Quote(name, source, price, basis, setup, minimum, eligible, daily, start, delay, day_zero)


def read_experiment(case: CaseEvidence, ad: str, scope: str, requested: bool = False) -> Experiment | None:
    r = case.request
    year = r.as_of.year
    deadline = _named_date(rf"(?:\bby (?:the )?|\breview is on |\bdeadline is )({_DATE})\b",
                           r.question, year)
    if deadline is None:
        deadline = _named_date(rf"\b({_DATE}) (?:result|readout) deadline\b", r.question, year)
    available = [p.limit for p in case.placements if (p.ad_id, p.scope_id) == (ad, scope)
                 and p.limit and max(p.limit.reported_on, p.limit.effective_on) <= r.as_of
                 and not _CURRENT.search(p.limit.reason)]
    limit = available[0] if len(available) == 1 else None
    reason = limit.reason if limit else ""
    start = _named_date(rf"\b(?:test slot is|new overlay begins|start) ({_DATE})\b", reason, year)
    lag = re.search(rf"\ballow ({_NUMBER}) (?:more )?days? after delivery\b", reason, re.I)
    lag_word = lag[1].lower() if lag else None
    review_days = (int(lag_word) if lag_word.isdigit() else _WORDS[lag_word]) if lag_word else None
    day_zero = "start date is day zero" in reason.lower()
    if limit and "slots are mutually exclusive" in reason.lower():
        named = re.findall(r"\b(Standard|Accelerated) (costs [^.]+\.)", reason, re.I)
        options = tuple(_quote(name.title(), limit.limit_id, clause, start, review_days, day_zero)
                        for name, clause in named)
        if len(options) == 2:
            return Experiment(deadline, True, options)
        return Experiment(deadline, True, (_quote("Unresolved signed slots", limit.limit_id, "", start,
                                                   review_days, day_zero),))
    if limit and (start or review_days is not None or "separate" in reason.lower() and "test slot" in reason.lower()):
        return Experiment(deadline, True, (_quote("Signed placement slot", limit.limit_id, reason, start,
                                                   review_days, day_zero),))
    quote = _quote("Stated test minimum", r.case_id, r.question)
    if (quote.price_usd is not None and "test" in r.question.lower() or deadline is not None and requested
            or requested and re.search(r"\b(?:signed quote|test inventory|priced|signed timeline)\b", r.question, re.I)):
        return Experiment(deadline, deadline is not None, (quote,))
    return None


def evaluate_quote(quote: Quote, experiment: Experiment, budget: Decimal, cutoff: date) -> dict:
    cost = (quote.price_usd * (2 if quote.price_basis == "per_arm" else 1) + quote.one_time_fee_usd
            if quote.price_usd is not None and quote.one_time_fee_usd is not None else None)
    fits_budget = cost <= budget if cost is not None else None
    missing, blockers, remedies = [], [], []
    if cost is None:
        missing.append("quote price, price basis or one-time fee")
    elif not fits_budget:
        blockers.append("budget")
        remedies.append(f"Add USD {cost - budget:.2f} to the test budget or secure a lower approved quote.")
    result_by = None
    fits_enrollment = None
    fits_deadline = None
    delivery_days = None
    if experiment.timing_required:
        n, available, daily = quote.minimum_per_arm, quote.eligible_per_arm, quote.daily_per_arm
        needed = (
            ("minimum unique participants per arm", n is not None and n > 0),
            ("approved unique audience per arm", available is not None and available >= 0),
            ("daily capacity per arm", daily is not None and daily >= 0),
            ("approved start date", quote.start_date is not None),
            ("reporting delay in full days", quote.review_days is not None and quote.review_days >= 0),
            ("result deadline", experiment.deadline is not None),
            ("day-zero convention", quote.day_zero),
        )
        missing.extend(label for label, present in needed if not present)
        if n is not None and n > 0 and available is not None and available >= 0:
            fits_enrollment = available >= n
            if not fits_enrollment:
                blockers.append("approved unique audience")
                remedies.append(f"Clear at least {n - available} more distinct eligible participants per arm.")
        if quote.start_date is not None and quote.start_date < cutoff:
            blockers.append("start date is before the cutoff")
            remedies.append("Obtain a newly approved start date and recalculate the result date.")
        if daily == 0:
            blockers.append("zero daily delivery capacity")
            remedies.append("Obtain positive approved daily capacity in both arms.")
        if n and daily and quote.start_date and quote.review_days is not None and quote.day_zero:
            delivery_days = (n + daily - 1) // daily
            result_by = quote.start_date + timedelta(days=delivery_days + quote.review_days)
            if experiment.deadline:
                fits_deadline = result_by <= experiment.deadline
                if not fits_deadline:
                    blockers.append("result deadline")
                    earlier = experiment.deadline - timedelta(days=delivery_days + quote.review_days)
                    if earlier < cutoff:
                        remedies.append(f"Move the result deadline to {result_by.isoformat()} or "
                                        "secure authorized higher throughput and recheck settlement.")
                    else:
                        remedies.append(f"Move the result deadline to {result_by.isoformat()} or clear an earlier "
                                        f"start no later than {earlier.isoformat()}.")
    return {
        "name": quote.name, "source_id": quote.source_id, "price_basis": quote.price_basis,
        "quoted_media_usd": quote.price_usd, "one_time_fee_usd": quote.one_time_fee_usd,
        "estimated_cost_usd": cost, "fits_budget": fits_budget,
        "minimum_per_arm": quote.minimum_per_arm, "eligible_per_arm": quote.eligible_per_arm,
        "daily_per_arm": quote.daily_per_arm, "fits_enrollment": fits_enrollment,
        "start_date": quote.start_date, "delivery_days": delivery_days, "review_days": quote.review_days,
        "result_date_if_enrolled": result_by, "deadline": experiment.deadline,
        "fits_deadline": fits_deadline, "day_zero": quote.day_zero,
        "status": "infeasible" if blockers else "unresolved" if missing else "feasible",
        "blocking_constraints": blockers, "missing_terms": missing, "remedies": remedies,
    }


def option_order(option: dict) -> tuple:
    """The slot with the larger feasible approved minimum is preferred."""
    return (-(option["minimum_per_arm"] or 0), option["estimated_cost_usd"] is None,
            option["estimated_cost_usd"] or Decimal(0), option["name"])


def assess_experiment(terms: Experiment, budget: Decimal, cutoff: date) -> dict:
    options = [evaluate_quote(q, terms, budget, cutoff) for q in terms.quotes]
    ranked = sorted(options, key=option_order)
    selected = next((x for x in ranked if x["status"] == "feasible"), None)
    reference = selected or ranked[0]
    status = ("feasible" if selected else "unresolved" if any(x["status"] == "unresolved" for x in options)
              else "infeasible")
    info = {
        "estimated_cost_usd": reference["estimated_cost_usd"], "available_for_test_usd": budget,
        "fits_budget": reference["fits_budget"], "feasibility_status": status,
        "selected_slot": selected["name"] if selected else None,
        "evaluated_slot": reference["name"], "experiment_options": options,
        "feasibility_scope": "budget, enrollment and result date" if terms.timing_required else "stated minimum budget",
    }
    if terms.timing_required:
        info["fits_deadline"] = reference["fits_deadline"]
    return info


def explain_experiment(result: dict) -> str:
    statements = []
    for slot in result["experiment_options"]:
        cost = slot["estimated_cost_usd"]
        detail = (f'{slot["name"]} costs USD {cost:.2f} against USD {result["available_for_test_usd"]:.2f} after rollout.'
                  if cost is not None else f'{slot["name"]} has no verified total price.')
        if slot["result_date_if_enrolled"]:
            date_text = slot["result_date_if_enrolled"].isoformat()
            deadline = slot["deadline"].isoformat() if slot["deadline"] else "unverified"
            detail += (f' It needs {slot["minimum_per_arm"]} unique people per arm, with '
                       f'{slot["eligible_per_arm"]} approved and {slot["daily_per_arm"]} per arm per day. '
                       f'{slot["delivery_days"]} delivery day(s) plus {slot["review_days"]} review day(s) '
                       f'give {date_text} if enrolled, against deadline {deadline}.')
        if slot["remedies"]:
            detail += " " + " ".join(slot["remedies"])
        if slot["missing_terms"]:
            detail += f' Unresolved terms include {", ".join(slot["missing_terms"])}.'
        statements.append(detail)
    if result["selected_slot"]:
        statements.append(f'Selected {result["selected_slot"]} under the {result["feasibility_scope"]} check.')
    else:
        statements.append(f'No slot is selected. Top-level quote amounts refer to {result["evaluated_slot"]}.')
    return " ".join(statements)
