"""Independent replay of the output contract against the input archive."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from fractions import Fraction
import json
import re

from campaign.api import EvidenceEngine

from .evidence_checks import CurrentGates
from .creative_checks import verify_creative_sections
from .terms_check import exact_object, financial_record, fixed_rollout, forecast, quote, safety_record

FIELDS = ("case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
          "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale")


@dataclass(frozen=True)
class CheckedAllocationInputs:
    """Cutoff facts recomputed by replay. No planner eligibility or score is accepted."""

    case: object
    scopes: dict
    limits: dict
    cohorts: dict
    clearance: dict
    economics: dict
    fixed: bool
    portfolio: bool


def _number(value, *, currency=False) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (Decimal, int)):
        raise ValueError(f"{value!r} must be a JSON number")
    value = Decimal(value)
    if not value.is_finite() or (currency and (value < 0 or value != value.quantize(Decimal(".01")))):
        raise ValueError(f"{value} must be finite" + (" and nonnegative in cents" if currency else ""))
    return value


def _check_number(value, expected, field):
    if expected is None:
        if value is not None:
            raise ValueError(f"{field} observed {value}, expected null")
    elif abs(_number(value) - expected) > Decimal("0.00000001"):
        raise ValueError(f"{field} observed {value}, expected {expected}")


def _latest(rows, cutoff):
    return max((x for x in rows if x.reported_on <= cutoff),
               key=lambda x: (x.reported_on, x.report_id), default=None)


def _require(obj, keys):
    if not isinstance(obj, dict) or not set(keys).issubset(obj):
        raise ValueError(f"observed {str(obj)[:100]}, expected fields {keys}")


def _pair(obj):
    _require(obj, ("ad_variant_id", "scope"))
    _require(obj["scope"], ("scope_id",))
    return obj["ad_variant_id"], obj["scope"]["scope_id"]


def _reject_constant(value):
    raise ValueError(f"non-finite JSON number {value}")


def validate_row(engine: EvidenceEngine, case_id: str, row: dict) -> list[str]:
    """Return case-specific errors. Never use the planner's metrics or pass flags as truth."""
    try:
        _validate(engine, case_id, row)
    except (ValueError, TypeError, KeyError, IndexError, InvalidOperation, AttributeError) as exc:
        return [f"{case_id}: {exc}"]
    return []


def _validate(engine, case_id, row, *, require_decision_lead=True):
    if tuple(row) != FIELDS:
        raise ValueError(f"columns observed {tuple(row)}, expected {FIELDS}")
    if row["case_id"] != case_id:
        raise ValueError(f"observed case ID {row['case_id']}, expected {case_id}")
    r = engine.samples.get(case_id) or engine.scored[case_id]
    db = engine.archive
    cutoff = r.as_of
    definition = engine.briefs[r.campaign_id].qualification.lower()
    window_days = 0
    if "within seven days" in definition:
        window_days = 7
    elif "within 48 hours" in definition:
        window_days = 3 if "within 24 hours" in definition and "of that install" in definition else 2
    data = {}
    for field in FIELDS:
        if field.endswith("_json"):
            text = row[field]
            if not isinstance(text, str) or "\n" in text or "\r" in text:
                raise ValueError(f"{field} must be single-line JSON")
            value = json.loads(text, parse_float=Decimal, parse_constant=_reject_constant)
            if not isinstance(value, list) or any(not isinstance(x, dict) for x in value):
                raise ValueError(f"{field} expected an array of objects, observed {str(value)[:80]}")
            data[field] = value
    if not row["rationale"].strip():
        raise ValueError("empty rationale, expected decision explanation")

    scopes = {s.scope_id: s for s in db.by_case[case_id]}
    deliveries = {d.delivery_id: d for scope in scopes for d in db.by_scope.get(scope, ())
                  if d.delivery_date <= cutoff}
    pairs = {(d.ad_id, d.scope_id) for d in deliveries.values()}
    allowed = {case_id, r.campaign_id, *scopes, *deliveries, *(a for a, s in pairs)}
    limits = {}
    for pair in pairs:
        ad, scope = pair
        valid = [v for v in db.limits.get((scope, ad), ())
                 if v.reported_on <= cutoff and v.effective_on <= cutoff]
        if valid:
            signed = [v for v in valid if not re.search(r"\b(provisional|preliminary|unsigned)\b|^next booking proposal", v.reason, re.I)]
            limits[pair] = max(signed or valid, key=lambda v: (v.effective_on, v.reported_on, v.limit_id))
            allowed.add(limits[pair].limit_id)

    required = {case_id, r.campaign_id}
    verified = {}
    gate_checks = CurrentGates(engine, case_id)
    named = set(re.findall(r"\bdelivery_\d+\b", r.question))
    for peer in gate_checks.case.peer_deliveries:
        if peer.delivery.delivery_id in named:
            allowed.update(x.report.report_id for x in (peer.qualifying, *peer.funnel, *peer.other_outcomes)
                           if x.report and peer.delivery.delivery_date <= x.report.reported_on <= cutoff)
    cohort_records = {}
    eligible_clearance = {}
    projections, economics = {}, {}
    text = r.question.lower()
    reservation = "full-budget alternatives" in text
    whole = "round the projected count down" in text or "rounding down" in text
    portfolio = "fixed booking options" in text and "combined projected" in text
    audit_required = "zero live-mode misroutes" in text
    seen = set()
    for obj in data["decision_metrics_json"]:
        pair = _pair(obj)
        _require(obj, ("primary", "secondary", "spend_usd", "qualifying_outcomes", "delivery_ids"))
        keys = obj["delivery_ids"]
        if not isinstance(keys, list) or len(keys) != 1 or keys[0] not in deliveries or keys[0] in seen:
            raise ValueError(f"observed deliveries {keys}, expected one unique visible delivery")
        key = keys[0]
        seen.add(key)
        d = deliveries[key]
        if pair != (d.ad_id, d.scope_id):
            raise ValueError(f"{key} observed {pair}, expected {(d.ad_id, d.scope_id)}")
        required.update([*pair, key])
        _check_number(obj["spend_usd"], d.spend_usd, f"{key} spend")
        outcomes = db.outcomes.get(key, ())
        qualifying = [v for v in outcomes if v.stage == "outcome" and v.event == r.success_event
                      and "operational dashboard export" not in (v.measurement_definition or "").lower()]
        if "signed seven-day reconciliation" in r.question.lower():
            qualifying = [v for v in qualifying if "signed seven-day reconciliation" in
                          (v.measurement_definition or "").lower()]
        outcome = _latest(qualifying, cutoff)
        review = _latest((v for v in db.secondary.get(key, ()) if v.metric == r.secondary_metric), cutoff)
        for event in {v.event for v in outcomes if v.stage == "funnel"}:
            current = _latest((v for v in outcomes if v.stage == "funnel" and v.event == event), cutoff)
            if current:
                allowed.add(current.report_id)
        for v in (outcome, review):
            if v:
                allowed.add(v.report_id)
                required.add(v.report_id)
                if v.reported_on < d.delivery_date:
                    raise ValueError(f"{key} {v.report_id} predates the delivery")
        count = outcome.count if outcome else None
        _check_number(obj["qualifying_outcomes"], count, f"{key} count")
        primary, secondary = obj["primary"], obj["secondary"]
        for metric in (primary, secondary):
            _require(metric, ("name", "unit", "status", "value", "source_ids"))
        _require(secondary, ("operator", "limit", "meets_limit", "numerator", "denominator"))
        price, unit_value, incentive, finance_source, price_source = quote(r, pair, limits.get(pair))
        expected = None
        state = "pending" if outcome and outcome.settles_on else "unavailable"
        if count is not None:
            if r.objective == "cost_per_outcome" and count > 0:
                expected = d.spend_usd / count
            elif r.objective == "max_confirmed_outcomes":
                expected = count
            elif r.objective == "net_value" and unit_value is not None and not reservation:
                expected = count * (unit_value - incentive) - d.spend_usd
            if expected is not None:
                state = "confirmed"
            if (d.delivery_date + timedelta(days=window_days) > cutoff or any(
                    word in (outcome.measurement_definition or "").lower()
                    for word in ("partial export", "partial window", "incomplete window",
                                 "incomplete reporting window", "only the first six hours", "final day is incomplete"))):
                state, expected = "partial_window", None
        unit = "count" if r.objective == "max_confirmed_outcomes" else "USD"
        if (primary["name"], primary["unit"], primary["status"]) != (r.objective, unit, state):
            raise ValueError(f"{key} primary observed {primary}, expected {r.objective} {unit} {state}")
        _check_number(primary["value"], expected, f"{key} primary")
        if primary["source_ids"] != ([key, outcome.report_id] if outcome else [key]):
            raise ValueError(f"{key} wrong primary sources {primary['source_ids']}")
        if secondary["source_ids"] != ([review.report_id] if review else []):
            raise ValueError(f"{key} wrong secondary sources {secondary['source_ids']}")
        n, den = (review.numerator, review.denominator) if review else (None, None)
        _check_number(secondary["numerator"], n, f"{key} numerator")
        _check_number(secondary["denominator"], den, f"{key} denominator")
        _check_number(secondary["limit"], r.secondary_limit_pct, f"{key} limit")
        rate = passed = None
        status = "unavailable"
        if den and den > 0 and n is not None and 0 <= n <= den:
            rate = Decimal(100 * n) / den
            if review.reported_on < d.delivery_date + timedelta(days=review.window_days):
                status = "partial_window"
            else:
                status = "confirmed"
                maximum = r.secondary_limit_pct * den
                passed = 100 * n <= maximum if r.secondary_operator == "<=" else 100 * n >= maximum
        elif den and den > 0 and n is None and review.settles_on:
            status = "pending"
        _check_number(secondary["value"], rate, f"{key} rate")
        if "margin_pp" in secondary:
            distance = None if rate is None else (r.secondary_limit_pct - rate if r.secondary_operator == "<="
                                                  else rate - r.secondary_limit_pct)
            _check_number(secondary["margin_pp"], distance, f"{key} percentage point margin")
        if (secondary["name"], secondary["operator"], secondary["unit"], secondary["status"]) != (
                r.secondary_metric, r.secondary_operator, "percent", status) or secondary["meets_limit"] is not passed:
            raise ValueError(f"{key} secondary observed {secondary}, expected {r.secondary_metric} "
                             f"{r.secondary_operator} {r.secondary_limit_pct}% {status}, pass {passed}")
        if "quality_margin" not in obj:
            raise ValueError(f"{key} missing quality margin")
        exact_object(obj["quality_margin"], safety_record(n, den, r.secondary_limit_pct,
                     r.secondary_operator, status), f"{key} quality margin", _check_number)
        eligible_count = count if state == "confirmed" or (
            reservation and state == "unavailable" and count is not None) else None
        hist = financial_record(eligible_count, unit_value, d.spend_usd, incentive, False) if not reservation else None
        quoted_outcomes = forecast(price, eligible_count, d.spend_usd, whole)
        projected = financial_record(quoted_outcomes, unit_value, price, incentive, True)
        if hist and obj.get("finance_source_id") != finance_source:
            raise ValueError(f"{key} incorrect contribution source")
        exact_object(obj.get("historical_finance"), hist, f"{key} historical finance", _check_number)
        expected_quote = (dict(status="projected", amount_usd=price, outcomes=quoted_outcomes,
                               financials=projected, source_id=price_source)
                          if quoted_outcomes is not None else None)
        exact_object(obj.get("quoted_projection"), expected_quote, f"{key} signed quote", _check_number)
        source = _latest((x for x in db.secondary.get(key, ()) if x.metric == "live_mode_misrouting_rate"), cutoff)
        audit_passed = not audit_required
        if audit_required and source:
            allowed.add(source.report_id)
            required.add(source.report_id)
            audit_status = "unavailable"
            audit_rate = audit_pass = None
            if source.denominator and source.numerator is not None and 0 <= source.numerator <= source.denominator:
                audit_rate = Decimal(100*source.numerator)/source.denominator
                mature = source.reported_on >= d.delivery_date + timedelta(days=source.window_days)
                audit_status = "confirmed" if mature else "partial_window"
                audit_pass = source.numerator == 0 if mature else None
            elif source.denominator and source.denominator > 0 and source.numerator is None and source.settles_on:
                audit_status = "pending"
            expected_audit = dict(name=source.metric, unit="percent", value=audit_rate, status=audit_status,
                                  operator="<=", limit=0, meets_limit=audit_pass, numerator=source.numerator,
                                  denominator=source.denominator, margin_pp=-audit_rate if audit_rate is not None
                                  else None, source_ids=[source.report_id])
            exact_object(obj.get("additional_audit"), expected_audit, f"{key} live audit", _check_number)
            audit_passed = audit_pass is True
        elif obj.get("additional_audit") is not None:
            raise ValueError(f"{key} unexpected additional audit")
        if obj.get("booking_projection") is not None:
            if pair in projections:
                raise ValueError(f"{pair} duplicated projection")
            projections[pair] = obj["booking_projection"]
        financial_basis = projected if price is not None else hist
        positive = r.objective != "net_value" or financial_basis and financial_basis["net_usd"] > 0
        economics[pair] = (expected_quote, unit_value, incentive, price_source)
        cleared, bounds = gate_checks.validate_placement(key, obj, limits, pair, allowed, required)
        cohort_records[key] = (d, outcome, review, status == "confirmed"
                               and bool(eligible_count) and d.spend_usd > 0)
        eligible_clearance[pair] = eligible_clearance.get(pair, True) and cleared
        if pair in verified:
            verified[pair] = (False, None, d)
        else:
            passes = passed is True
            if bounds is not None:
                passes = ((bounds.observed_failures + bounds.maximum_additional) * 100
                          <= r.secondary_limit_pct * bounds.denominator)
            ok = portfolio or (bool(eligible_count) and d.spend_usd > 0 and passes)
            if "worst-case" in text and not gate_checks.bounds:
                ok = False
            verified[pair] = (ok and audit_passed and positive, eligible_count, d)
    for obj in data["decision_metrics_json"]:
        d = deliveries[obj["delivery_ids"][0]]
        gate_checks.verify_pool(obj, d, cohort_records, verified, _check_number)
    if seen != set(deliveries):
        raise ValueError(f"missing delivery metrics {sorted(set(deliveries) - seen)}")
    for rec in data["creative_recommendations_json"]:
        _require(rec, ("ad_variant_id", "element", "proposed_change"))
        if rec["ad_variant_id"] is not None and rec["ad_variant_id"] not in {a for a, _ in pairs}:
            raise ValueError(f"unknown creative {rec['ad_variant_id']}")
    for test in data["comparisons_json"]:
        _require(test, ("status", "comparison_id", "arms", "varied", "held_fixed"))
        if test["status"] not in ("analyzed", "proposed"):
            raise ValueError(f"unknown comparison status {test['status']}")
        for k in ("arms", "varied", "held_fixed"):
            if not isinstance(test[k], list) or not all(isinstance(v, str) for v in test[k]):
                raise ValueError(f"{k} expected a list of strings")
        _require(test, ("decision_rule" if test["status"] == "proposed" else "finding",))

    used, booked = defaultdict(Decimal), set()
    shared = re.search(r"shared cap covers (ad_\d+) and (ad_\d+)", r.question, re.I)
    shared_used = Decimal(0)
    amounts = {}
    fixed = reservation or "complete block" in text or "signed contribution terms published and effective" in text
    for allocation in data["allocations_json"]:
        pair = _pair(allocation)
        _require(allocation, ("allocation_usd",))
        amount = _number(allocation["allocation_usd"], currency=True)
        if pair not in pairs or pair in booked or amount <= 0:
            raise ValueError(f"observed {pair} USD {amount}, expected unique known positive placement")
        booked.add(pair)
        amounts[pair] = amount
        ad, scope = pair
        ok, count, d = verified[pair]
        minimum = re.search(r"at least (\d+) confirmed outcomes", r.question, re.I)
        if minimum and (count is None or count < int(minimum[1])):
            raise ValueError(f"{pair} observed {count} outcomes, expected at least {minimum[1]}")
        if not eligible_clearance.get(pair, False):
            raise ValueError(f"{pair} has no passing creative clearance")
        if (not ok or scopes[scope].eligible != 1 or db.ads[ad].ad_source != "campaign"
                or db.ads[ad].campaign_id != r.campaign_id):
            raise ValueError(f"{pair} observed USD {amount}, expected eligible confirmed placement that passes applicable checks")
        used[scope] += amount
        cap = scopes[scope].max_spend_usd
        if cap is not None and used[scope] > cap:
            raise ValueError(f"{scope} observed USD {used[scope]}, expected at most {cap}")
        limit = limits.get(pair)
        expected_quote, unit_value, incentive, price_source = economics[pair]
        if fixed and (not expected_quote or amount != expected_quote["amount_usd"] or
                      (reservation and amount != r.budget_usd)):
            raise ValueError(f"{pair} must be booked as one complete signed block")
        if limit:
            required.add(limit.limit_id)
            if re.search(r"\b(provisional|preliminary|unsigned)\b|^next booking proposal", limit.reason, re.I):
                raise ValueError(f"{pair} has provisional approval")
            if limit.max_spend_usd is not None and amount > limit.max_spend_usd:
                raise ValueError(f"{pair} observed USD {amount}, expected at most {limit.max_spend_usd}")
            if limit.remaining_capacity is not None and not portfolio:
                volume = expected_quote["outcomes"] if fixed else Fraction(amount * count) / Fraction(d.spend_usd)
                if volume > limit.remaining_capacity:
                    raise ValueError(f"{pair} USD {amount} exceeds capacity {limit.remaining_capacity}")
        if not portfolio and (fixed or r.objective != "cost_per_outcome"):
            outcome_projection = expected_quote["outcomes"] if fixed else forecast(amount, count, d.spend_usd, False)
            estimate = dict(status="projected", amount_usd=amount, outcomes=outcome_projection,
                            source_id=price_source if fixed else d.delivery_id)
            finance = financial_record(outcome_projection, unit_value, amount, incentive, True)
            if finance is not None:
                estimate["financials"] = finance
            exact_object(projections.get(pair), estimate, f"{pair} booking projection", _check_number)
        if shared and ad in shared.groups():
            shared_used += amount
    if fixed and len(booked) > 1:
        raise ValueError("more than one exclusive block")
    if portfolio and amounts:
        signed_counts = fixed_rollout(r, scopes, amounts, projections, _check_number)
        for pair, volume in signed_counts.items():
            limit = limits.get(pair)
            if limit and limit.remaining_capacity is not None and volume > limit.remaining_capacity:
                raise ValueError(f"{pair} exceeds projected fulfillment capacity")
    needs_projection = booked if fixed or portfolio or r.objective != "cost_per_outcome" else set()
    if set(projections) != needs_projection:
        raise ValueError("booking projections must match funded placements")
    if shared and shared_used:
        terms = [(day, Decimal(value)) for day, value in re.findall(
            r"shared cap published and effective on (\S+) (?:was|is) \$([\d]+(?:\.\d+)?)", r.question, re.I)
                 if day <= cutoff.isoformat()]
        if not terms or shared_used > max(terms)[1]:
            raise ValueError(f"shared spend {shared_used} exceeds active terms {terms}")
    left = _number(Decimal(row["unallocated_budget_usd"]), currency=True)
    total = sum(used.values()) + left
    if total != r.budget_usd:
        raise ValueError(f"budget observed {total}, expected {r.budget_usd}")
    verify_creative_sections(gate_checks.case, gate_checks.pools, data, left, allowed, required)
    cited = set()
    for ref in data["evidence_refs_json"]:
        _require(ref, ("source_id", "detail"))
        if ref["source_id"] not in allowed or not isinstance(ref["detail"], str) or not ref["detail"].strip():
            raise ValueError(f"invalid evidence {ref}, expected visible in-case source and detail")
        cited.add(ref["source_id"])
    if required - cited:
        raise ValueError(f"missing required citations {sorted(required - cited)}")
    if require_decision_lead:
        if amounts:
            placements = ", ".join(f"USD {amount:.2f} for {ad} in {scope}" for (ad, scope), amount in amounts.items())
            lead = f"Book {placements}. Keep USD {left:.2f} unallocated."
        else:
            lead = f"Commit USD 0.00 and keep USD {left:.2f} unallocated."
        if not row["rationale"].startswith(lead + " "):
            raise ValueError("rationale decision lead differs from the verified allocation amounts or unallocated balance")
    return CheckedAllocationInputs(gate_checks.case, scopes, limits, verified,
                                   eligible_clearance, economics, fixed, portfolio)
