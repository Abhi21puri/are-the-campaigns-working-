"""Answer explicit benchmark and funnel questions from the cited cutoff evidence."""

import re

from .explain import number, rate
from .metrics import ratio
from .records import Status


BENCHMARK = re.compile(r"\bbenchmark\b|reference extract|engagement target", re.I)
FUNNEL = re.compile(r"\b(?:why|how)\b.{0,95}\b(?:differ|disagree|funnel|checkout starts|report ranks|"
                    r"dashboard|headline count|raw activity|breakdown)\b|explain which breakdown|"
                    r"rebuild the comparison|reconcile the assignment audit|show both arms|"
                    r"did the comparison actually establish", re.I)
_WINDOW = re.compile(r"reporting window (\d{4}-\d\d-\d\d) through (\d{4}-\d\d-\d\d)", re.I)
_CONTEXT = ("country", "region", "audience", "platform", "channel", "device", "os", "language", "age_band")


def record(observation, refs):
    row = observation.report
    count = f"{row.count:,}" if row.count is not None else "no published count"
    definition = f" {row.measurement_definition}" if row.measurement_definition else ""
    refs[row.report_id] = (f"{row.delivery_id} recorded {count} for {row.event} "
                           f"on {row.reported_on} ({observation.status.value}).{definition}")
    return f"{count} {row.event.replace('_', ' ')} ({row.report_id})"


def reporting_window(observation):
    match = _WINDOW.search(observation.report.measurement_definition or "")
    return match.groups() if match else None


def matching_context(a, b):
    return all(getattr(a, field) == getattr(b, field) for field in _CONTEXT)


def benchmark(case, candidates, advice, refs):
    q = case.request.question
    match = re.search(r"\bdelivery_\d+\b", q)
    name = match[0] if match else "The requested reference delivery"
    item = next((x for x in (*case.deliveries, *case.peer_deliveries) if x.delivery.delivery_id == name), None)
    if item is None:
        return (f"{name} has no cutoff-eligible extract in the retrieved scope. "
                "A published delivery and matching measurement record are needed before using it as a target. "
                "The reference does not enter the rollout decision."), False

    scopes = {s.scope_id: s for s in (*case.eligible_scopes, *case.excluded_scopes, *case.peer_scopes)}
    scope = scopes[item.delivery.scope_id]
    ad = next(a for a in case.ads if a.ad_id == item.delivery.ad_id)
    refs[name] = f"Reference extract for {ad.ad_id} in {scope.scope_id}; delivery dated {item.delivery.delivery_date}."
    refs[scope.scope_id] = f"Reference audience {scope.audience} in {scope.region or scope.country} on {scope.channel}."
    reports = {x.report.event: x for x in item.funnel}
    client = [(c, obs) for c in candidates if c.placement.candidate
              for obs in c.evidence.funnel if obs.report.event == "outbound_click" and reporting_window(obs)]
    local = next(((c, obs) for c, obs in client if matching_context(scope, c.scope)), None)
    partial_sessions = reports.get("landing_engaged_session"), reports.get("landing_page_session")

    if all(partial_sessions):
        n, d = partial_sessions
        activity = (f"{name} reports {record(n, refs)} and {record(d, refs)}. "
                    "The final day is incomplete, and these session counts use a different denominator from delivery impressions. "
                    "The extract cannot supply a comparable settled benchmark.")
    else:
        metric = reports.get("outbound_click") or reports.get("engagement_interaction")
        if metric is None:
            return f"{name} has no confirmed comparable engagement report. Keep it out of the rollout calculation.", False
        reference_count = record(metric, refs)
        delivered = item.delivery.impressions
        pct = ratio(metric.report.count, delivered, 100) if metric.status == Status.CONFIRMED else None
        reference_window = reporting_window(metric)
        window = f" over {' through '.join(reference_window)}" if reference_window else ""
        count_text = f" on {delivered:,} impressions ({number(pct)}%)" if pct is not None else ""
        activity = f"{name} recorded {reference_count}{count_text}{window}."
        if local:
            c, obs = local
            local_count = record(obs, refs)
            local_window = reporting_window(obs)
            local_impressions = c.evidence.delivery.impressions
            comparable = (metric.report.event == obs.report.event and reference_window == local_window
                          and reference_window and pct is not None and obs.status == Status.CONFIRMED
                          and local_impressions > 0 and metric.report.count == item.delivery.clicks
                          and obs.report.count == c.evidence.delivery.clicks
                          and str(item.delivery.delivery_date) == reference_window[1]
                          and str(c.evidence.delivery.delivery_date) == local_window[1])
            if comparable:
                client_rate = ratio(obs.report.count, local_impressions, 100)
                activity += (f" The matched client extract {c.delivery_id} had {local_count} on "
                             f"{local_impressions:,} impressions ({number(client_rate)}%). "
                             "The matched audience, placement and reporting dates support a directional outbound-click "
                             "target for a creative test.")
            else:
                reasons = []
                if metric.report.event != obs.report.event:
                    reasons.append("the reference event and client outbound clicks count different actions")
                if reference_window != local_window:
                    reasons.append("the reporting dates differ")
                if not reasons:
                    reasons.append("a complete common reporting window and settled counts are required")
                activity += (f" Client delivery {c.delivery_id} records {local_count} over "
                             f"{' through '.join(local_window)}. Keep the rates separate because " + " and ".join(reasons) + ".")
        else:
            activity += (" A matching client audience, placement and measurement window could not be established. "
                         "Keep the reported activity as context only.")

    outcome = item.qualifying
    if outcome.status == Status.CONFIRMED:
        activity += f" Its stated goal records {record(outcome, refs)}."
        if item.secondary.status != Status.CONFIRMED:
            activity += " There is no confirmed matching secondary review for that extract."
    else:
        alternatives = [x for x in item.other_outcomes if x.status == Status.CONFIRMED]
        if alternatives:
            activity += f" Its separate outcome is {record(alternatives[0], refs)}."
        activity += f" It has no confirmed {case.request.success_event.replace('_', ' ')} count."
    if scope.eligible == 0:
        activity += f" Historical scope {scope.scope_id} is not eligible for this booking."
    activity += " Use the eligible client cohorts and their qualifying and secondary results for rollout."
    peer_idea = "idea from the peer" in q.lower()
    named_peer_ads = {ad.ad_id for ad in case.ads if ad.ad_source == "peer" and ad.brand.casefold() in q.casefold()}
    creative_cited = any(named_peer_ads.intersection(x["source_ids"]) and x["element"] == "peer-inspired opening copy"
                         for x in advice.recommendations)
    if peer_idea and not creative_cited:
        activity += " The requested creative idea still needs a verified example from the named peer."
    return activity, not peer_idea or creative_cited


def scope_breakdown(case, candidates, bookings):
    local = [c for c in candidates if c.placement.candidate]
    varied = [k for k in ("region", "audience", "channel", "language", "age_band", "device", "os")
              if len({getattr(c.scope, k) for c in local}) > 1]
    dimensions = ", ".join(k.replace("_", " ") for k in varied) or "placement scope and ad"
    facts = []
    for c in local:
        dimensions_seen = ", ".join(str(getattr(c.scope, k)) for k in varied if getattr(c.scope, k))
        metric = c.primary
        value = f"{number(metric.value)} {metric.name.replace('_', ' ')}" if metric.value is not None else metric.status.value
        outcome = c.evidence.qualifying.report
        source = f", {outcome.report_id}" if outcome else ""
        qualified = f"{c.count} qualifying outcomes" if c.evidence.qualifying.status == Status.CONFIRMED else "unsettled qualifying outcomes"
        facts.append(f"{c.scope.scope_id} {c.ad} ({dimensions_seen or c.scope.channel}, {c.delivery_id}{source}) "
                     f"had {qualified}, {value}, and {rate(c)} on review")
    book_scope = ", ".join(dict.fromkeys(b.candidate.scope.scope_id for b in bookings))
    action = (f"The selected scope is {book_scope} after the objective, review and spend limits."
              if bookings else "These scope-level results do not authorize a booking under the current gates.")
    unit = case.request.success_event.replace("_", " ")
    return (f"Compare eligible deliveries by {dimensions} using {unit} and the secondary review. "
            + "; ".join(facts) + f". {action} These observed breakdowns do not isolate a device or audience effect."), bool(facts)


def disagreement(case, candidates, refs):
    q = case.request.question.lower()
    stage_terms = (("announcements scheduled", "announcement_scheduled"), ("orders placed", "order_placed"),
                   ("checkout starts", "checkout_start"), ("gross orders", "featured_units_ordered"),
                   ("playset carts", "playset_cart"), ("parlour directions taps", "parlour_directions_tap"),
                   ("starter projects created", "starter_project_created"))
    requested = [(label, key) for label, key in stage_terms if label in q]
    if not requested:
        return "", False
    found = set()
    details = []
    for c in candidates:
        if not c.placement.candidate:
            continue
        stages = [x for x in c.evidence.funnel if x.status == Status.CONFIRMED
                  and any(key in x.report.event for _, key in requested)]
        if not stages:
            continue
        found.update(key for _, key in requested if any(key in x.report.event for x in stages))
        early = ", ".join(record(x, refs) for x in stages)
        y = c.evidence.qualifying
        final = record(y, refs) if y.status == Status.CONFIRMED else f"{y.status.value} qualifying evidence"
        details.append(f"{c.ad} in {c.scope.scope_id} ({c.delivery_id}) shows {early} and {final}")
    missing = [label for label, key in requested if key not in found]
    text = ". ".join(details) + ". " if details else ""
    text += (f"The qualification rule in {case.request.campaign_id} is explicit. {case.brief.qualification.rstrip('.')}. "
             "The earlier activity and qualifying cohort use different definitions. Apply the primary objective "
             "to qualifying results and keep the secondary gate in force.")
    if "featured_units_ordered" in found:
        text += " The gross export counts units. Checkout starts require their own event count."
    if missing:
        text += (f" There is no confirmed report for {', '.join(missing)} in the selected scopes. "
                 "The stage-by-stage difference remains unmeasurable from the supplied counts.")
    return text, bool(details and not missing)


def pending_evidence(candidates, request):
    for c in candidates:
        if not c.placement.candidate:
            continue
        for label, obs in (("qualifying outcome", c.evidence.qualifying), ("secondary review", c.evidence.secondary)):
            if obs.status == Status.CONFIRMED or label == "secondary review" and c.bounds:
                continue
            row = obs.report
            cited = f" ({row.report_id})" if row else ""
            when = f" Expected settlement is {row.settles_on}." if row and row.settles_on else ""
            if when and row.settles_on > request.decision_deadline:
                when += f" This is after the {request.decision_deadline} decision deadline."
            gate = (f" Recheck {request.secondary_metric.replace('_', ' ')} against "
                    f"{request.secondary_operator} {number(request.secondary_limit_pct)}%." if label == "secondary review" else "")
            yield (f"{c.ad} in {c.scope.scope_id} ({c.delivery_id}) has {obs.status.value} {label} evidence{cited}."
                   f"{when} A matching settled record is required to use this delivery for booking.{gate}")


def assess_questions(case, candidates, bookings, advice, analyzed):
    q = case.request.question
    refs = {}
    answers = {}
    if BENCHMARK.search(q):
        note, resolved = benchmark(case, candidates, advice, refs)
        answers["benchmark_question"] = {"note": note, "resolved": resolved}
    if FUNNEL.search(q):
        if "explain which breakdown" in q.lower():
            note, resolved = scope_breakdown(case, candidates, bookings)
        elif "final result disagree" in q.lower():
            note, resolved = disagreement(case, candidates, refs)
        elif analyzed:
            note = "The completed comparison gives the assigned deliveries, observed outcomes, secondary results and current rollout conditions."
            resolved = all(x["arm_results"] and all(arm["summary"] for arm in x["arm_results"]) for x in analyzed)
        else:
            note = "The requested comparison has no cutoff-eligible arm readout to support an effect claim."
            resolved = False
        answers["funnel_or_comparison_question"] = {"note": note, "resolved": resolved}
    return answers, refs
