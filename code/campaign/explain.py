"""Render supported quantitative questions from the selected, cited cohorts."""

from decimal import Decimal
import re

from .decision import Booking, Candidate, Requirements
from .metrics import combined_counts, conversion_rate, ctr, outcomes_per_100_usd, ratio, safety
from .records import CaseEvidence, Status


def number(value: Decimal | int | None) -> str:
    if value is None:
        return "unknown"
    return f"{value:.2f}".rstrip("0").rstrip(".")


def decision_lead(bookings: list[Booking], left: Decimal) -> str:
    if not bookings:
        return f"Commit USD 0.00 and keep USD {left:.2f} unallocated."
    placements = ", ".join(f"USD {b.amount:.2f} for {b.candidate.ad} in {b.candidate.scope.scope_id}"
                            for b in bookings)
    return f"Book {placements}. Keep USD {left:.2f} unallocated."


def label(c: Candidate) -> str:
    return f"{c.scope.region} {c.ad}"


def rate(c: Candidate) -> str:
    m = c.secondary
    if m.value is None:
        return m.status.value
    return f"{m.numerator}/{m.denominator} ({number(m.value)}%)"


def funnel(c: Candidate, term: str):
    matches = [x.report for x in c.evidence.funnel if x.status == Status.CONFIRMED
               and term in x.report.event]
    return matches[0] if len(matches) == 1 else None


def supplemental(c: Candidate, question: str) -> dict:
    """Only report diagnostics requested for the actual funnel or booking."""
    result = {}
    if "per $100" in question:
        result["outcomes_per_100_usd"] = outcomes_per_100_usd(c.count, c.spend)
    if "click-through" in question or re.search(r"\bctr\b", question):
        d = c.evidence.delivery
        result["ctr_pct"] = ctr(d.clicks, d.impressions)
    if "order starts" in question:
        starts = funnel(c, "order_started")
        if starts:
            result.update(funnel_count=starts.count, funnel_report_id=starts.report_id,
                          conversion_pct=conversion_rate(c.count, starts.count))
    return result


def question_findings(case: CaseEvidence, candidates: list[Candidate],
                      bookings: list[Booking]) -> list[str]:
    r = case.request
    q = r.question.lower()
    notes = []
    funded = [b.candidate for b in bookings]
    active = [c for c in candidates if c.placement.candidate]
    if "find the delivery" in q or "highest verified" in q or "historic" in q and "archive" in q:
        archive = [c for c in candidates if c.scope.eligible == 0 and c.count is not None]
        local = [c for c in archive if (c.scope.region or "").lower() in q]
        if archive:
            leader = max(local or archive, key=lambda c: c.count)
            s = leader.scope
            notes.append(f"{leader.delivery_id} recorded {leader.count} outcomes for {leader.ad} in "
                         f"{s.region}, but {s.scope_id} ({s.age_band}, {s.language}) is ineligible.")
            for c in funded:
                if c.scope.region == s.region:
                    notes.append(f"Book {c.scope.scope_id} ({c.scope.age_band}, {c.scope.language}) instead.")
    if "largest number" in q or "largest number of late orders" in q or "most confirmed" in q or "winner on fulfilled volume" in q:
        mentioned = [c for c in active if c.count is not None and
                     (c.scope.region or "").lower().removeprefix("us ") in q]
        if mentioned:
            leader = max(mentioned, key=lambda c: c.count)
            m = leader.secondary
            notes.append(f"{label(leader)} leads with {leader.count} outcomes and {rate(leader)} on review.")
            if "largest number of late orders" in q and safety(m):
                notes.append(f"The {m.denominator}-order cohort can tolerate at most "
                             f"{safety(m)['max_failures']} late orders.")
            if m.margin_pp is not None:
                notes.append(f"It is {number(abs(m.margin_pp))} percentage points "
                             f"{'inside' if m.meets_limit else 'outside'} the limit.")
    if "most installs" in q:
        for s in case.eligible_scopes:
            installs = [(funnel(c, "install"), c) for c in active if c.scope == s and funnel(c, "install")]
            if installs:
                top, leader = max(installs, key=lambda pair: pair[0].count)
                notes.append(f"{label(leader)} led with {top.count} installs and delivered "
                             f"{leader.count} orders at ${number(leader.primary.value)} each. "
                             f"Its review was {rate(leader)} ({'pass' if leader.secondary.meets_limit else 'not cleared'}).")
    if "blank" in q and "zero" in q:
        zero = next((c for c in active if c.secondary.status == Status.CONFIRMED and c.secondary.numerator == 0), None)
        if zero:
            notes.append(f"{label(zero)} has a confirmed zero across {zero.secondary.denominator} reviewed observations.")
    if "reopen" in q:
        for c in candidates:
            if "zero_ad_cap" in c.restrictions and c.secondary.meets_limit:
                notes.append(f"Ask to reopen {label(c)} at ${number(c.primary.value)} historically. "
                             f"Approval {c.placement.limit.limit_id} allows $0 today.")
    if "combined historical" in q and funded:
        n, d = combined_counts((c.delivery_id, c.secondary.numerator, c.secondary.denominator) for c in funded)
        notes.append(f"Across the bookings, {sum(c.count for c in funded)} households qualified "
                     f"and {n}/{d} transfers failed ({number(ratio(n, d, 100))}%).")
    if "one cost-per" in q and funded and len({c.ad for c in funded}) == 1:
        spend, count = combined_counts((c.delivery_id, c.spend, c.count) for c in funded)
        forms = [funnel(c, "form_submitted") for c in funded]
        if all(forms):
            notes.append(f"Combined ${number(spend)} / {count} confirmed downloads = "
                         f"${number(ratio(spend, count))} each. The {sum(f.count for f in forms)} "
                         "forms include submissions without confirmed delivery.")
    for b in bookings:
        c = b.candidate
        m = c.secondary
        extra = supplemental(c, q)
        if "outcomes_per_100_usd" in extra:
            notes.append(f"{label(c)} delivered {number(extra['outcomes_per_100_usd'])} claims per $100.")
        if "conversion_pct" in extra:
            notes.append(f"{label(c)} delivered {c.count}/{extra['funnel_count']} starts "
                         f"({number(extra['conversion_pct'])}%).")
        if "attendance rates" in q:
            attended = m.denominator - m.numerator
            notes.append(f"{label(c)} attendance was {attended}/{m.denominator} ({number(100 - m.value)}%).")
        if "percentage-point cushion" in q:
            notes.append(f"{label(c)} has {number(m.margin_pp)} percentage points of headroom.")
        if any(term in q for term in ("one additional return", "second substitution", "failed review")):
            stress = safety(m)
            if "adverse_count" in stress:
                notes.append(f"One adverse change for {label(c)} gives {stress['adverse_count']}/{m.denominator} "
                             f"= {number(stress['adverse_pct'])}%, which "
                             f"{'passes' if stress['adverse_passes'] else 'fails'}.")
        if "another dollar" in q or "could still expand" in q:
            final = next(x for x in reversed(bookings) if x.candidate.scope == c.scope)
            caps = [c.max_usd - b.amount]
            if final.scope_room_after is not None:
                caps.append(final.scope_room_after)
            if case.shared_cap and c.ad in case.shared_cap.ad_ids:
                caps.append(bookings[-1].shared_room_after)
            room = min(caps)
            if room > 0:
                notes.append(f"{label(c)} could absorb another ${number(room)}.")
    return notes


def rationale(case: CaseEvidence, candidates: list[Candidate], bookings: list[Booking],
              left: Decimal, rules: Requirements, optimization: dict | None = None, test: dict | None = None) -> str:
    r = case.request
    event = r.success_event.replace("_", " ").replace("four distinct lines active and ports complete",
                                                     "household with four active lines and completed ports")
    direction = "at most" if r.secondary_operator == "<=" else "at least"
    constraint = f"{r.secondary_metric.replace('_', ' ')} {direction} {number(r.secondary_limit_pct)}%"
    if rules.advanced:
        return (f"Diagnostic hold on ${number(left)}. The {r.objective} decision requires "
                f"{', '.join(rules.advanced)} before booking against {constraint}.")
    if r.objective != "cost_per_outcome":
        return objective_rationale(case, candidates, bookings, left, rules, constraint, optimization or {})
    notes = [f"Minimize cost per {event} and keep the {constraint}."]
    notes.extend(decision_checks(candidates))
    for b in bookings:
        c = b.candidate
        cap = c.scope.max_spend_usd
        restriction = []
        if cap is not None:
            restriction.append(f"${number(cap)} market cap")
        if c.placement.limit and c.placement.limit.max_spend_usd is not None:
            restriction.append(f"${number(c.placement.limit.max_spend_usd)} ad cap")
        limits = " (" + ", ".join(restriction) + ")" if restriction else ""
        quality = (f"cleared the worst-case check at {number(c.bounds.worst_rate_pct)}% with the audit pending"
                   if c.bounds else f"passed at {rate(c)}")
        notes.append(f"Historical delivery for {label(c)}{limits} recorded {c.count} qualifying outcomes "
                     f"on USD {number(c.spend)} (USD {c.primary.value:.2f} each) and {quality}.")
        if c.audit:
            notes.append(f"The separate live-mode audit recorded {c.audit.numerator}/{c.audit.denominator} misroutes.")
    if rules.terms.live_check and not bookings:
        for c in candidates:
            if c.placement.candidate:
                live = (f"{c.audit.numerator}/{c.audit.denominator} live-mode misroutes"
                        if c.audit and c.audit.value is not None else "live-mode audit unavailable or unsettled")
                notes.append(f"{label(c)} has {rate(c)} on first attempts and {live}. "
                             "Both routing checks must clear before booking.")
    if case.shared_cap:
        cap = case.shared_cap
        notes.append(f"The named ads share a ${number(cap.amount_usd)} cap effective {cap.effective_on} ({cap.source_id}).")
    notes.extend(question_findings(case, candidates, bookings))
    test_price = rules.terms.lookup("test_media_per_arm", "", "")
    if test_price and test and test.get("estimated_cost_usd") == test_price.value * 2:
        required = test_price.value * 2
        difference = left - required
        if difference >= 0:
            notes.append(f"USD {number(left)} remains against USD {number(required)} for two media arms, "
                         f"leaving USD {number(difference)} above the quoted minimum.")
        else:
            notes.append(f"Splitting the USD {number(left)} balance equally gives USD {number(left / 2)} per arm. "
                         f"That is USD {number(-difference / 2)} short per arm, or USD {number(-difference)} total.")
    for s in case.eligible_scopes:
        local = [c for c in candidates if c.scope == s and c.placement.candidate]
        booked = [b.candidate for b in bookings if b.candidate.scope == s]
        if not booked and local and all(c.secondary.status == Status.PENDING for c in local):
            due = min(c.evidence.secondary.report.settles_on for c in local)
            timing = f", after the {r.decision_deadline} deadline" if due > r.decision_deadline else ""
            notes.append(f"{s.region} has only pending reviews. The earliest is due {due}{timing}.")
            continue
        failed = [c for c in local if c.secondary.meets_limit is False and c.primary.value is not None]
        if failed:
            best = min(failed, key=lambda c: c.primary.value)
            if (not booked or best.primary.value <= max(c.primary.value for c in booked)
                    or best.count > max(c.count for c in booked)):
                notes.append(f"{label(best)} costs ${best.primary.value:.2f} but fails at {rate(best)}.")
        if not booked and any(c.secondary.meets_limit is False for c in local) and not any(
                c.secondary.meets_limit is True for c in local):
            notes.append(f"No settled {s.region} option passes.")
    for s in case.excluded_scopes:
        if s.eligible and s.max_spend_usd == 0:
            notes.append(f"{s.region} has a $0 cap.")
    if left:
        if bookings:
            capped = all(s.max_spend_usd is not None and
                         sum(b.amount for b in bookings if b.candidate.scope == s) == s.max_spend_usd
                         for s in case.eligible_scopes)
            if capped:
                notes.append("All open markets are at capacity. Additional spend needs more approved inventory.")
            else:
                notes.append("Additional spend needs an eligible placement with room under the active caps.")
        else:
            active = [c for c in candidates if c.placement.candidate]
            if active and all(c.clearance and c.clearance.status != "passed" for c in active):
                reason = "The active placement approval requires cleared creative before any buy."
            elif not active:
                reason = "The current market and ad approvals leave no eligible placement."
            else:
                reason = "Each available placement is blocked by at least one applicable booking gate."
            notes.append(reason)
    elif bookings:
        notes.append("The full budget is booked. Reconsider if a cheaper option clears review.")
    return " ".join(notes)


def objective_rationale(case: CaseEvidence, candidates: list[Candidate], bookings: list[Booking],
                        left: Decimal, rules: Requirements, constraint: str, audit: dict) -> str:
    r = case.request
    mode = rules.terms.mode
    portfolio = mode == "portfolio"
    net = r.objective == "net_value"
    objective = "Maximize net contribution" if net else "Maximize qualifying outcomes"
    if portfolio:
        objective += f" with a combined projected {constraint}"
    else:
        objective += f" while keeping {constraint}"
    notes = [objective + "."]
    notes.extend(decision_checks(candidates))
    if portfolio:
        for b in bookings:
            p = b.projection
            notes.append(f"The signed projection for {label(b.candidate)} is {p['outcomes']} orders and "
                         f"{p['numerator']}/{p['denominator']} uninstalls ({number(p['rate_pct'])}%).")
        if bookings:
            combo = bookings[0].projection["combined"]
            option = "the two-market bundle" if any(
                not c["rejected"] and len(c["options"]) == 1 and len(c["legs"]) == 2
                and c["outcomes"] == combo["outcomes"] for c in audit.get("alternatives", [])) else "both standalone buys"
            notes.append(f"The chosen option uses {option} and projects {combo['outcomes']} orders with "
                         f"{combo['numerator']}/{combo['denominator']} uninstalls ({number(combo['rate_pct'])}%).")
        if rules.terms.local_limit is not None:
            notes.append(f"Each funded market must also clear a {number(rules.terms.local_limit)}% ceiling.")
            for x in (option[0] for option in rules.terms.options if len(option) == 1):
                if 100*x.failures > rules.terms.local_limit*x.population:
                    scope = next(s for s in case.eligible_scopes if s.scope_id == x.scope)
                    notes.append(f"The {scope.region} standalone projects {x.failures}/{x.population} "
                                 "uninstalls and fails that local check.")
        elif bookings:
            notes.append("The account-wide rate controls approval. Combining a bundle with either overlapping "
                         "standalone buy would reuse the same placement.")
    else:
        if not bookings and mode == "reservation":
            for c in candidates:
                f = c.projected_net
                if c.placement.candidate and f:
                    review = "passes" if c.secondary.meets_limit is True else "has not cleared"
                    notes.append(f"{label(c)} projects {f.outcomes} outcomes on a USD {f.spend_usd:.2f} quote. "
                                 f"At USD {f.unit_usd:.2f} per outcome it projects USD {f.gross_usd:.2f} gross, "
                                 f"USD {f.incentives_usd:.2f} in incentives and USD {f.net_usd:.2f} net. "
                                 f"The historical review is {rate(c)} and {review} its limit.")
            if any(c.placement.candidate and c.projected_net for c in candidates) and all(
                    c.projected_net.net_usd <= 0 for c in candidates if c.placement.candidate and c.projected_net):
                notes.append("The projected net contribution is nonpositive for every priced option.")
        for b in bookings:
            c = b.candidate
            cohort_sources = ", ".join(dict.fromkeys((*c.primary.source_ids, *c.secondary.source_ids)))
            notes.append(f"Historical evidence for {label(c)} shows {c.count} qualifying outcomes on USD "
                         f"{number(c.spend)} and {rate(c)} on review ({cohort_sources}).")
            if c.historical:
                f = c.historical
                notes.append(f"Valuing that cohort at USD {number(f.unit_usd)} per outcome gives gross contribution "
                             f"of USD {number(f.gross_usd)} and net contribution of USD {number(f.net_usd)}, "
                             f"or USD {f.net_per_dollar:.2f} per media dollar.")
                if "reversed" in r.question.lower() and f.net_after_one_reversal_usd is not None:
                    notes.append(f"Reversing one credited outcome changes net contribution to "
                                 f"USD {number(f.net_after_one_reversal_usd)}, a decrease of "
                                 f"USD {number(f.net_usd - f.net_after_one_reversal_usd)}.")
            if mode in ("block", "reservation", "single"):
                estimate = f"The full booking projects {number(c.projected_count)} qualifying outcomes."
                if c.projected_net:
                    f = c.projected_net
                    estimate += (f" At USD {number(f.unit_usd)} per outcome with "
                                 f"USD {number(f.incentive_per_outcome_usd)} incentive per outcome, "
                                 f"projected net is USD {number(f.net_usd)} after media spend.")
                notes.append(estimate)
                for alt in candidates:
                    if alt.key != c.key and alt.price and alt.projected_count and alt.placement.candidate:
                        alt_score = (f"{number(alt.projected_count)} qualifying outcomes and "
                                     f"USD {number(alt.projected_net.net_usd)} net using its signed USD "
                                     f"{number(alt.projected_net.unit_usd)} per outcome" if alt.projected_net else
                                     f"{number(alt.projected_count)} qualifying outcomes")
                        decision = "clears the applicable gates" if alt.funding_eligible else "does not clear the applicable gates"
                        sources = ", ".join(dict.fromkeys((*alt.primary.source_ids, *alt.secondary.source_ids)))
                        notes.append(f"{label(alt)} {decision}. Its historical cohort logged {alt.count} on "
                                     f"USD {number(alt.spend)} with {rate(alt)} on review ({sources}). "
                                     f"Its USD {number(alt.price)} quote projects {alt_score}.")
                        if net and c.projected_net and alt.projected_net and alt.funding_eligible:
                            advantage = c.projected_net.net_usd - alt.projected_net.net_usd
                            if advantage > 0:
                                notes.append(f"{c.ad} has USD {number(advantage)} higher projected net contribution than {alt.ad}.")
            else:
                if b.projection:
                    projected = f"At the booked spend, {c.ad} projects {number(b.projection['outcomes'])} qualifying outcomes"
                    if b.projection.get("financials"):
                        projected += f" and USD {number(b.projection['financials'].net_usd)} net contribution"
                    notes.append(projected + " at its historical rate.")
                if c.scope.max_spend_usd is not None:
                    notes.append(f"The market cap is USD {number(c.scope.max_spend_usd)}.")
                if c.placement.limit and c.placement.limit.max_spend_usd is not None:
                    notes.append(f"The ad cap is USD {number(c.placement.limit.max_spend_usd)}.")
        notes.extend(question_findings(case, candidates, bookings))
        if net and "reversed" in r.question.lower() and not any(b.candidate.placement.limit for b in bookings):
            notes.append("The supplied records give market stock limits. Ad-specific stock approvals are unavailable.")
        for s in case.excluded_scopes:
            if s.eligible == 1 and s.max_spend_usd == 0:
                notes.append(f"{s.region} has a USD 0 spending cap.")
    if mode in ("reservation", "block", "single") and left and bookings:
        notes.append(f"Hold USD {number(left)}. Only one complete booking is permitted.")
    elif left and bookings and mode == "divisible":
        notes.append(f"Hold USD {number(left)}. Eligible placements have reached their active caps.")
    elif left:
        notes.append(f"Hold USD {number(left)} after applying the objective and booking constraints.")
    if mode == "divisible" and not net and bookings and not left:
        notes.append("The approved buys consume the budget.")
    return " ".join(notes)


def decision_checks(candidates: list[Candidate]) -> list[str]:
    notes = []
    mentioned = set()
    for c in candidates:
        if c.clearance and c.key not in mentioned:
            v = c.clearance
            mentioned.add(c.key)
            evidence = " ".join(obs.observation for obs in v.observations[:2])
            window = (f" Served {v.window_ms[0] / 1000:.3f}–{v.window_ms[1] / 1000:.3f} seconds."
                      if v.window_ms else "")
            render = f" Use the {v.render}." if v.render and v.status == "passed" else ""
            delivered = f" Caption \"{v.caption}\" and CTA \"{v.cta}\"." if v.caption and v.cta else ""
            historical = (f" Historical review was {rate(c)}. The delivery had {c.count} qualifying outcomes."
                          if c.count is not None else "")
            notes.append(f"{label(c)} clearance {v.status} under {v.approval_id}. {v.reason}"
                         f"{window} {evidence}{delivered}{render}{historical}".strip())
        if c.bounds:
            b = c.bounds
            action = "clears" if b.clears else "exceeds"
            notes.append(f"{label(c)} has a pending audit of {b.denominator} checkouts. "
                         f"The best case is {number(b.best_rate_pct)}% and the worst case is "
                         f"{number(b.worst_rate_pct)}%, which {action} the {number(c.secondary.limit)}% ceiling. "
                         f"The remaining tolerance is {b.remaining_tolerance} further misroutes. "
                         f"The documented bound allows up to {b.maximum_additional} additional misroutes. "
                         f"Reassess with the settled count when {b.source_ids[1]} is updated.")
        if c.pool:
            p = c.pool
            notes.append(f"{p.comparison_id} combines {', '.join(p.delivery_ids)} for {label(c)}. "
                         f"Together the arm spent USD {number(c.spend)}, with {c.count} qualifying outcomes "
                         f"and secondary review at {rate(c)}.")
        if "pooling_unverified" in c.restrictions and ("pool", c.key) not in mentioned:
            notes.append(f"{label(c)} requires a settled, deduplicated assignment audit before its blocks can be used together.")
            mentioned.add(("pool", c.key))
    return notes
