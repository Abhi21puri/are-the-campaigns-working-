"""Independently replay arithmetic from cutoff-selected experiment terms."""

from datetime import timedelta

from campaign.experiment_feasibility import read_experiment


def _replay_candidate(quote, terms, budget, cutoff):
    total = None
    if quote.price_usd is not None and quote.one_time_fee_usd is not None:
        total = quote.price_usd + quote.one_time_fee_usd
        if quote.price_basis == "per_arm":
            total += quote.price_usd
    checks = {"budget": None if total is None else budget >= total}
    start, lag = quote.start_date, quote.review_days
    required, audience, capacity = quote.minimum_per_arm, quote.eligible_per_arm, quote.daily_per_arm
    delivery_days, estimated, seats, on_time = None, None, None, None
    missing = []
    if total is None:
        missing.append("quote price, price basis or one-time fee")
    if terms.timing_required:
        checks["start date is before the cutoff"] = start is not None and start >= cutoff if start else None
        checks["zero daily delivery capacity"] = capacity > 0 if capacity is not None else None
        if required is not None and required > 0 and audience is not None and audience >= 0:
            seats = audience >= required
        checks["approved unique audience"] = seats
        if required and capacity and start and lag is not None and quote.day_zero:
            full_days, leftover = divmod(required, capacity)
            delivery_days = full_days + bool(leftover)
            estimated = start + timedelta(days=delivery_days) + timedelta(days=lag)
            if terms.deadline:
                on_time = terms.deadline >= estimated
        checks["result deadline"] = on_time
        for field, verified in (
            ("minimum unique participants per arm", required is not None and required > 0),
            ("approved unique audience per arm", audience is not None and audience >= 0),
            ("daily capacity per arm", capacity is not None and capacity >= 0),
            ("approved start date", start is not None),
            ("reporting delay in full days", lag is not None and lag >= 0),
            ("result deadline", terms.deadline is not None),
            ("day-zero convention", quote.day_zero),
        ):
            if not verified:
                missing.append(field)
    blockers = [k for k, v in checks.items() if v is False]
    status = "infeasible" if blockers else "unresolved" if missing else "feasible"
    fmt = lambda date: date.isoformat() if date else None
    return {
        "name": quote.name, "source_id": quote.source_id, "price_basis": quote.price_basis,
        "quoted_media_usd": quote.price_usd, "one_time_fee_usd": quote.one_time_fee_usd,
        "estimated_cost_usd": total, "fits_budget": checks["budget"],
        "minimum_per_arm": required, "eligible_per_arm": audience, "daily_per_arm": capacity,
        "fits_enrollment": seats, "start_date": fmt(start), "delivery_days": delivery_days, "review_days": lag,
        "result_date_if_enrolled": fmt(estimated), "deadline": fmt(terms.deadline),
        "fits_deadline": on_time, "day_zero": quote.day_zero,
        "status": status, "blocking_constraints": blockers, "missing_terms": missing,
    }


def verify_experiment(case, row, available, sources):
    terms = read_experiment(case, row["ad_variant_id"], row["scope_id"],
                            requested="feasibility_status" in row)
    if terms is None:
        if "experiment_options" in row or "estimated_cost_usd" in row or "fits_deadline" in row:
            raise ValueError("experiment quotes or dates are not supported by current terms")
        return
    checks = [_replay_candidate(q, terms, available, case.request.as_of) for q in terms.quotes]
    options = row.get("experiment_options")
    if not isinstance(options, list) or len(options) != len(checks):
        raise ValueError("one or more current signed experiment options were omitted")
    for observed, expected in zip(options, checks, strict=True):
        if expected["source_id"] not in sources:
            raise ValueError("experiment price or deadline has no current source reference")
        for field, value in expected.items():
            actual = observed.get(field)
            if field == "blocking_constraints":
                if not isinstance(actual, list) or sorted(actual) != sorted(value):
                    raise ValueError(f'{observed["name"]} experiment has incorrect binding constraints')
            elif field not in observed or actual != value or isinstance(value, bool) and actual is not value:
                raise ValueError(f'{expected["name"]} experiment {field} differs from the signed terms')
        if expected["blocking_constraints"] and not observed.get("remedies"):
            raise ValueError("infeasible experiment must explain what to change")
    ranked = sorted(checks, key=lambda x: (-(x["minimum_per_arm"] or 0), x["estimated_cost_usd"] is None,
                                           x["estimated_cost_usd"] or 0, x["name"]))
    viable = [o for o in ranked if o["status"] == "feasible"]
    best = viable[0] if viable else None
    reference = best or ranked[0]
    status = ("feasible" if best else "unresolved" if any(o["status"] == "unresolved" for o in ranked)
              else "infeasible")
    outer = dict(feasibility_status=status, selected_slot=best["name"] if best else None,
                 evaluated_slot=reference["name"], fits_budget=reference["fits_budget"],
                 estimated_cost_usd=reference["estimated_cost_usd"], available_for_test_usd=available,
                 feasibility_scope="budget, enrollment and result date" if terms.timing_required
                 else "stated minimum budget")
    if terms.timing_required:
        outer["fits_deadline"] = reference["fits_deadline"]
    elif "fits_deadline" in row:
        raise ValueError("experiment claims timing feasibility without a stated result deadline")
    for field, value in outer.items():
        actual = row.get(field)
        if field not in row or actual != value or isinstance(value, bool) and actual is not value:
            raise ValueError(f"experiment {field} disagrees with the best eligible quote")
    if not isinstance(row.get("feasibility_explanation"), str) or not row["feasibility_explanation"].strip():
        raise ValueError("experiment must explain price, schedule or constraints")
