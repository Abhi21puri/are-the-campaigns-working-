"""Replay financial and fixed-booking claims independently from planner calculations."""

from decimal import Decimal as D
from itertools import chain, combinations
from math import ceil, floor
from fractions import Fraction
import re


def quote(request, pair, limit):
    """Return price, contribution, incentive and the authorizing source."""
    price, unit = None, request.outcome_value_usd
    incentive = request.incentive_cost_usd or D(0)
    finance_source, price_source = request.case_id, None
    question = request.question.lower()
    dated = re.search(r"signed contribution terms published and effective on (\d{4}-\d\d-\d\d)", question)
    if dated and dated[1] <= str(request.as_of):
        sentence = question[dated.end():].split(". these amounts", 1)[0]
        terms = dict((ad, D(value)) for value, ad in re.findall(r"\$(\d+(?:\.\d+)?)\D+?(ad_\d+)", sentence))
        if pair[0] in terms:
            unit, incentive = terms[pair[0]], D(0)
        fixed = re.search(r"one more \$(\d+(?:\.\d+)?) block", question)
        if fixed:
            price, price_source = D(fixed[1]), request.case_id
    if limit and not re.search(r"\b(provisional|preliminary|unsigned)\b", limit.reason, re.I):
        if "complete block" in question and limit.reason.startswith("Signed indivisible booking"):
            price, price_source = D(re.search(r"\$(\d+(?:\.\d+)?) total", limit.reason)[1]), limit.limit_id
        if "full-budget alternatives" in question and limit.reason.startswith("Signed account finance terms"):
            usd = [D(x) for x in re.findall(r"\$(\d+(?:\.\d+)?)", limit.reason)]
            price, unit = usd
            price_source = finance_source = limit.limit_id
    return price, unit, incentive, finance_source, price_source


def financial_record(count, unit, spend, incentive, projected):
    if count is None or unit is None:
        return None
    gross = unit * count
    deduction = incentive * count
    net = gross - deduction - spend
    return dict(outcomes=count, unit_usd=unit, spend_usd=spend, incentive_per_outcome_usd=incentive,
                gross_usd=gross, incentives_usd=deduction, net_usd=net,
                net_per_dollar=net / spend if spend else None,
                net_after_one_reversal_usd=net - unit + incentive if count and not projected else None,
                status="projected" if projected else "confirmed")


def forecast(price, count, spend, whole):
    if price is None or count is None or spend <= 0:
        return None
    exact = Fraction(price * count) / Fraction(spend)
    return exact.numerator // exact.denominator if whole else D(exact.numerator)/D(exact.denominator)


def safety_record(n, d, limit, op, state):
    if state != "confirmed":
        return {}
    if op == ">=":
        bound = ceil(Fraction(limit) * d / 100)
        result = dict(min_successes=bound, count_margin=n-bound)
        change = n - 1
        passed = change >= bound
    else:
        bound = floor(Fraction(limit) * d / 100)
        result = dict(max_failures=bound, count_margin=bound-n)
        change = n + 1
        passed = change <= bound
    if 0 <= change <= d:
        result.update(adverse_count=change, adverse_pct=D(change * 100)/d, adverse_passes=passed)
    return result


def exact_object(actual, expected, field, check_number):
    if expected is None:
        if actual is not None:
            raise ValueError(f"{field} should be unavailable")
    elif not isinstance(actual, dict) or actual.keys() != expected.keys():
        raise ValueError(f"{field} expected {tuple(expected)}")
    else:
        for name, value in expected.items():
            if isinstance(value, dict):
                exact_object(actual[name], value, f"{field} {name}", check_number)
            elif type(value) in (int, D) or value is None:
                check_number(actual[name], value, f"{field} {name}")
            elif actual[name] != value or type(actual[name]) != type(value):
                raise ValueError(f"{field} wrong {name}")


def portfolio_options(request, scopes):
    """Read fixed option legs, including the signed forecast and review counts."""
    text = request.question
    places = {s.region: s.scope_id for s in scopes.values() if s.eligible == 1}
    standalone = []
    for sentence in text.split(". "):
        amounts = re.findall(r"\$(\d+)", sentence)
        if not amounts or "expected uninstall" not in sentence:
            continue
        ad, region = re.search(r"on (ad_\d+) in ([\w ]+) for \d+", sentence).groups()
        orders, installs, uninstalls = map(int, re.findall(r"(\d+) (?:qualifying orders|installs|expected uninstall)", sentence))
        standalone.append([((ad, places[region]), D(amounts[0]), orders, uninstalls, installs)])
    bundle = re.search(r"Two-market bundle: (.*?)\. The bundle projects (.*?)\. ", text)
    if not bundle or len(standalone) != 2:
        raise ValueError("unrecognized signed portfolio")
    cohorts = re.findall(r"(\d+)(?: uninstall)? from (\d+) ([\w ]+?) installs", bundle[2])
    counts = {region: (int(n), int(d)) for n, d, region in cohorts}
    legs = [((ad, places[region]), D(price), int(orders), *counts[region])
            for price, region, ad, orders in re.findall(r"\$(\d+) on ([\w ]+) (ad_\d+) for (\d+)", bundle[1])]
    return [*standalone, legs]


def fixed_rollout(request, scopes, allocations, projections, check_number):
    """Match the purchased legs to complete signed options and pool counts."""
    text = request.question
    options = portfolio_options(request, scopes)
    matches = []
    for size in range(len(options)+1):
        for subset in combinations(options, size):
            plan = list(chain.from_iterable(subset))
            prices = {leg[0]: leg[1] for leg in plan}
            if len(prices) == len(plan) and prices == allocations:
                matches.append(plan)
    if not matches:
        raise ValueError("fixed booking prices or overlap violated")
    if not allocations:
        return {}
    if len(matches) != 1:
        raise ValueError("ambiguous signed option combination")
    plan = matches[0]
    volume, n, d = (sum(x[i] for x in plan) for i in (2, 3, 4))
    if 100*n > request.secondary_limit_pct*d:
        raise ValueError("combined projected rate exceeds the rollout ceiling")
    local = re.search(r"(\d+(?:\.\d+)?)% uninstall cap in every funded market", text)
    pooled = dict(outcomes=volume, numerator=n, denominator=d, rate_pct=D(n*100)/d)
    markets, projected = {}, {}
    for key, price, orders, failures, installs in plan:
        top, bottom = markets.get(key[1], (0, 0))
        markets[key[1]] = top + failures, bottom + installs
        exact_object(projections.get(key), dict(status="projected", source_id=request.case_id,
                     amount_usd=price, outcomes=orders, numerator=failures, denominator=installs,
                     rate_pct=D(failures*100)/installs, combined=pooled), "booking projected rate and counts", check_number)
        projected[key] = orders
    if local and any(100*top > D(local[1])*bottom for top, bottom in markets.values()):
        raise ValueError("funded market exceeds its projected rate ceiling")
    return projected
