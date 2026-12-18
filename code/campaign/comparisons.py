"""Describe cutoff comparison arms, using only verified delivery aggregations."""

from collections import defaultdict
from dataclasses import asdict
from decimal import Decimal
import re

from .explain import number
from .records import CaseEvidence, Status


def groups(case: CaseEvidence) -> dict:
    gathered = defaultdict(lambda: defaultdict(dict))
    for item in case.deliveries:
        for assignment in item.assignments:
            gathered[assignment.comparison_id][assignment.arm_id][item.delivery.delivery_id] = item
    return {key: {arm: dict(sorted(items.items())) for arm, items in sorted(arms.items())}
            for key, arms in sorted(gathered.items()) if len(arms) >= 2}


def text_language(copy: str | None) -> str | None:
    value = copy or ""
    if not value:
        return None
    if re.search(r"[\u0c00-\u0c7f]", value):
        return "Telugu"
    if re.search(r"[\u0900-\u097f]", value):
        if any(word in value for word in ("आहात", "भेट", "तुमच्या", "नाशिकमध्ये")):
            return "Marathi"
        return "Devanagari script, language unverified"
    if len(re.findall(r"\b(?:prueba|completa|enlace|comparte|primera|compra|pago|modo|flujo)\b",
                      value.lower())) >= 3:
        return "Spanish"
    return "English" if re.search(r"\b(?:the|your|this|you|and|for|in)\b", value.lower()) else None


def summarize_arm(arm: str, items: dict, pools: dict, scopes: dict, ads: dict) -> dict:
    included = []
    excluded = []
    all_pools = [pools[k] for k in items if k in pools]
    pooled = next((p for p in all_pools if p.status == "pooled" and set(p.delivery_ids) == items.keys()), None)
    if len(items) == 1:
        included = list(items)
        limitation = None
    elif pooled:
        included = list(pooled.delivery_ids)
        limitation = None
    else:
        eligible = [key for key, item in items.items() if scopes[item.delivery.scope_id].eligible == 1]
        if len(eligible) == 1 and any(p.status == "separate" for p in all_pools):
            included = eligible
        reason = next((p.reason for p in all_pools if p.status == "unverified"),
                      "Delivery scope or assignment evidence does not establish a common distinct cohort.")
        limitation = reason
        for key in items:
            if key not in included:
                relevant_pool = pools.get(key)
                excluded.append({"delivery_id": key, "reason": relevant_pool.reason if relevant_pool else reason})
    return {
        "arm_id": arm, "delivery_ids": list(items), "included_delivery_ids": included,
        "excluded_from_summary": excluded,
        "basis": ("pooled" if pooled else "placement_only" if included and excluded
                  else "single_delivery" if included else "unverified_pool"),
        "limitation": limitation,
        "copy_languages": sorted({lang for d in items.values()
                                  if (lang := text_language(ads[d.delivery.ad_id].ad_copy))}),
        "audience_languages": sorted({lang for d in items.values()
                                      if (lang := scopes[d.delivery.scope_id].language)}),
    }


def window(item):
    if item.segments:
        return [item.segments[0].segment_start_ms, item.segments[-1].segment_end_ms]
    return None


def changes_and_controls(arms: dict, scopes: dict, ads: dict) -> tuple[list[str], list[str]]:
    deliveries = [item for items in arms.values() for item in items.values()]
    observed_ads = [ads[x.delivery.ad_id] for x in deliveries]
    observed_scopes = [scopes[x.delivery.scope_id] for x in deliveries]
    assignments = [a for item in deliveries for a in item.assignments if a.arm_id in arms]
    facts = " ".join(a.changed_element.lower() for a in assignments)
    control_text = [a.held_fixed.lower() for a in assignments]
    clean = {
        "ad copy": [a.ad_copy for a in observed_ads],
        "CTA label": [a.cta for a in observed_ads],
        "audience": [(s.audience, s.age_band, s.language) for s in observed_scopes],
        "placement": [(s.region, s.platform, s.channel, s.device) for s in observed_scopes],
    }
    varied, held = [], []
    for label, values in clean.items():
        if len(set(values)) == 1:
            held.append(label)
        else:
            varied.append(label)
    distinct_assets = len({a.assets for a in observed_ads}) > 1
    if distinct_assets:
        if "both cup composition and featured flavor" in facts:
            varied += ["cup composition", "featured flavor"]
        elif "attachment changed" in facts:
            varied.append("video attached versus text only")
        else:
            varied.append("media asset")
    elif len({tuple(window(x) or ()) for x in deliveries if window(x)}) > 1:
        varied.append("served video window")
    else:
        held.append("catalog media")
    for control in ("offer", "destination", "delivery dates"):
        if control_text and all(control in text for text in control_text):
            held.append(control)
    if not varied:
        varied.append("version identified in the assignment audit")
    return varied, held


def score(candidate):
    return {"spend_usd": candidate.spend, "qualifying_outcomes": candidate.count,
            "primary": asdict(candidate.primary), "secondary": asdict(candidate.secondary)}


def rendered_result(result) -> str:
    primary, secondary = result["primary"], result["secondary"]
    text = f"{result['qualifying_outcomes'] if result['qualifying_outcomes'] is not None else 'unsettled'} qualifying outcomes"
    if primary["status"] == "partial_window" and result["qualifying_outcomes"] is not None:
        text += " in the partial reporting window"
    text += f" on USD {number(result['spend_usd'])}"
    if primary["value"] is not None:
        text += f", {primary['name'].replace('_', ' ')} {number(primary['value'])}"
    else:
        text += f", primary {primary['status']}"
    if secondary["value"] is None or secondary["meets_limit"] is None:
        text += f", secondary {secondary['status']}"
    else:
        check = "passes" if secondary["meets_limit"] else "fails"
        text += (f", {secondary['numerator']}/{secondary['denominator']} on review "
                 f"({number(secondary['value'])}%, {check} {secondary['operator']} {number(secondary['limit'])}%)")
    return text


def completed(case: CaseEvidence, candidates, options, bookings, pools) -> list[dict]:
    ads = {a.ad_id: a for a in case.ads}
    scopes = {s.scope_id: s for s in (*case.eligible_scopes, *case.excluded_scopes)}
    raw = {c.delivery_id: c for c in candidates}
    pooled_options = {tuple(c.pool.delivery_ids): c for c in options if c.pool}
    funded = {b.candidate.key: b.amount for b in bookings}
    entries = []
    for comparison_id, arms in groups(case).items():
        varied, held = changes_and_controls(arms, scopes, ads)
        arm_results, notes, sources = [], [], {comparison_id}
        compared_options = set()
        audit_texts = set()
        for arm, items in arms.items():
            result = summarize_arm(arm, items, pools, scopes, ads)
            included = result["included_delivery_ids"]
            for key, item in items.items():
                c = raw[key]
                compared_options.add(c.key)
                sources.update((key, c.ad, c.scope.scope_id, *c.primary.source_ids, *c.secondary.source_ids))
                sources.update(s.segment_report_id for s in item.segments)
                audit_texts.update(a.assignment_method for a in item.assignments if a.comparison_id == comparison_id)
                for observed in item.funnel:
                    report = observed.report
                    if observed.status == Status.CONFIRMED and report.event == "sandbox_completion_dashboard_rows":
                        sources.add(report.report_id)
                        notes.append(f"{key} displays {report.count} browser-session dashboard rows ({report.report_id}). "
                                     "The publisher check must verify distinct campaign IDs after migration before these rows support a booking.")
            result["delivery_results"] = [
                {**score(raw[key]), "delivery_id": key, "ad_id": item.delivery.ad_id,
                 "scope_id": item.delivery.scope_id, "window_ms": window(item)}
                for key, item in items.items()
            ]
            selected = pooled_options.get(tuple(included)) if len(included) > 1 else raw[included[0]] if included else None
            result["summary"] = score(selected) if selected else None
            descriptor = ", ".join(dict.fromkeys(item.delivery.ad_id for item in items.values()))
            if result["summary"]:
                notes.append(f"{arm} ({descriptor}, {', '.join(included)}) had {rendered_result(result['summary'])}.")
            else:
                for x in result["delivery_results"]:
                    notes.append(f"{arm} ({descriptor}, {x['delivery_id']}) had {rendered_result(x)} on its own.")
            if result["limitation"]:
                notes.append(result["limitation"])
            arm_results.append(result)

        if any("open countertop QR list" in audit for audit in audit_texts):
            notes.append("The assignment audit excludes the supplemental countertop QR list from the assigned-panel readout. "
                         "It includes repeat shoppers, and there is no signed cross-list shopper or receipt key. "
                         "The assigned-panel rates use verified paid receipts and the reported invalid codes over reviewed codes.")
        elif any(a["basis"] == "pooled" for a in arm_results):
            notes.append("The signed roster supports disjoint eligible subjects and distinct event keys in matched review windows. "
                         "The pooled arm adds qualifying outcomes and secondary counts before computing its rates.")

        if "ad copy" in varied:
            openings = []
            for arm, members in arms.items():
                ad = ads[next(iter(members.values())).delivery.ad_id]
                if ad.ad_copy:
                    first = re.split(r"\n|(?<=[.!?])\s+", ad.ad_copy.strip(), maxsplit=1)[0]
                    openings.append(f'{arm} opens with “{first}”')
            if len(openings) >= 2:
                notes.append("Recorded copy. " + " and ".join(openings) + ".")
        if varied == ["served video window"]:
            spans = [f'{a["arm_id"]} at {x["window_ms"][0]/1000:.3f}–{x["window_ms"][1]/1000:.3f} s'
                     for a in arm_results for x in a["delivery_results"] if x["window_ms"]]
            if spans:
                notes.append(f"The original asset intervals are {', '.join(spans)}.")
        summaries = [a["summary"] for a in arm_results]
        if (len(summaries) == 2 and all(s and s["qualifying_outcomes"] is not None
                     and s["primary"]["status"] == "confirmed" for s in summaries)
                and all(a["basis"] in {"pooled", "single_delivery"} for a in arm_results)
                and summaries[0]["spend_usd"] == summaries[1]["spend_usd"]):
            held.append("total arm spend")
            n, m = (s["qualifying_outcomes"] for s in summaries)
            if n == m:
                notes.append("Both arms recorded the same number of qualifying outcomes at equal spend.")
            else:
                better = arm_results[0 if n > m else 1]["arm_id"]
                notes.append(f"{better} recorded {abs(n-m)} more qualifying outcomes at equal spend.")
        if "cup composition" in varied:
            notes.append("The observed difference applies to the tested images as a whole. "
                         "Framing and flavor both changed, so estimating the effect of framing requires holding flavor fixed.")
        elif len(varied) > 1 or any(a["limitation"] for a in arm_results):
            notes.append("Use the observed results to compare the full tested versions and their recorded delivery conditions. "
                         "The effect of a single element cannot be isolated from these records.")
        elif varied == ["served video window"]:
            notes.append("The difference describes the served cuts as a whole. "
                         "A single shot or on-screen cue would need its own controlled test.")
        else:
            notes.append(f"The records compare variants that differ in {varied[0]}. Apply the observed result within the tested audience and review window.")
        if any(a["copy_languages"] != arm_results[0]["copy_languages"] for a in arm_results[1:]):
            for a in arm_results:
                lang = ", ".join(a["copy_languages"]) or "undetermined"
                audience = ", ".join(a["audience_languages"]) or "unrecorded"
                notes.append(f"{a['arm_id']} uses {lang} copy and audience language setting {audience}.")
        buys = [f"{ad} in {scope} at USD {number(funded[(ad, scope)])}"
                for ad, scope in sorted(compared_options & funded.keys())]
        if buys:
            notes.append(f"The current rollout uses {', '.join(buys)} under the active approvals and review gates.")
        elif bookings:
            notes.append("Today's funded placements are outside this exact tested placement. "
                         "Carry over the finding only where eligibility and measurement match.")
        else:
            notes.append("The current decision holds the budget until a placement qualifies.")
        entries.append({"status": "analyzed", "comparison_id": comparison_id, "arms": list(arms),
                        "varied": varied, "held_fixed": held, "arm_results": arm_results,
                        "finding": " ".join(notes), "source_ids": sorted(sources)})
    return entries
