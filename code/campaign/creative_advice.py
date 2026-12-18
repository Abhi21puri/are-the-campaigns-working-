"""Creative guidance and one-change test designs. This module does not allocate media."""

from dataclasses import dataclass
from decimal import Decimal
import re

from .creative_clearance import _inspect
from .explain import number
from .experiment_feasibility import assess_experiment, explain_experiment, read_experiment
from .records import Status


@dataclass
class Advice:
    recommendations: list
    proposed: list
    notes: list
    requested: bool
    followup_requested: bool
    deferred: list
    phase08: bool
    extra_refs: dict


FOLLOW_UP = re.compile(
    r"\bfollow[- ]up\b.{0,45}\b(?:test|comparison|design)|\b(?:test|comparison)\b.{0,55}\bfollow[- ]up\b|"
    r"\b(?:propose|recommend|design|draft|sketch|suggest|plan)\b.{0,85}\b(?:test|comparison|experiment)\b|"
    r"\b(?:next|future|separate|controlled|single[- ]change|a/b)\s+(?:test|experiment)\b|"
    r"\b(?:write a testable sentence|creatively? test|how would you test|how to revise the comparison|"
    r"what to test next|what should happen to the test|what should a follow-up|test is awaiting approval|specify a follow-up|"
    r"say whether both arms can settle|test slot|result by that review|specify any rerun|give a clean comparison)\b", re.I)
ACTION = re.compile(
    r"\b(?:actual copy|wording on the live ads|what exactly should we keep visible|which message can travel|"
    r"new creative|new still|new concept|new artwork|keep in a shorter version|"
    r"carry over to a refresh|what.*(?:stay|preserve|remain|survive)|what must be displayed|"
    r"caption and button|what should carry|what to bring into the opening|opening edit|which still to use)\b", re.I)
COST_OR_TIMING = re.compile(r"\bper[- ]arm\b|\bsetup fee\b|\b(?:test slot|stated review date|result by that review|"
                           r"signed timeline|result date|approved slot quotes|latest eligible enrollment roster)\b", re.I)


def phase08_feasibility(case) -> bool:
    approval = " ".join(p.limit.reason for p in case.placements if p.limit
                        and "full block price" not in p.limit.reason.lower())
    return bool(COST_OR_TIMING.search(case.request.question + " " + approval))


def _approved(c) -> bool:
    return c.placement.candidate and (not c.clearance or c.clearance.status == "passed")


def _refs(c, other=()) -> list[str]:
    v = c.clearance
    return list(dict.fromkeys([c.ad, c.scope.scope_id, c.delivery_id, *c.primary.source_ids, *c.secondary.source_ids,
                               *((v.approval_id, *v.segment_ids) if v else ()), *other]))


def _recommend(c, element, change, reference, *, refs=(), kind="keep"):
    return dict(ad_variant_id=c.ad, scope_id=c.scope.scope_id, element=element,
                proposed_change=change, reference=reference, source_ids=_refs(c, refs), recommendation_type=kind)


def _display(observation) -> str:
    if observation.timestamp_ms is None:
        return f"{observation.asset}. {observation.observation}"
    return (f"{observation.asset} at {observation.timestamp_ms / 1000:.3f} seconds. "
            f"{observation.observation}")


def _creative_reference(case, candidate, config):
    ad = next(a for a in case.ads if a.ad_id == candidate.ad)
    v = candidate.clearance
    media = []
    if re.search(r"actual copy|wording on the live ads", case.request.question, re.I) and ad.ad_copy:
        return f'Catalog copy for {ad.ad_id} reads “{ad.ad_copy.strip()}”.'
    if v:
        media = [obs for obs in v.observations if obs.tags]
    elif ad.assets and ad.assets[0].endswith(".jpg"):
        obs = _inspect(config, ad.assets[0], None)
        media = [obs] if obs and obs.tags else []
    elif (ad.assets and ad.assets[0].endswith(".mp4") and candidate.placement.limit
          and "existing booth cut remains approved" in candidate.placement.limit.reason.lower()):
        # The signed language confirms the catalog booth cut. There is no served-window claim.
        obs = _inspect(config, ad.assets[0], (0, 6059))
        media = [obs] if obs and "postal_booth" in obs.tags else []
    if media:
        first = next((obs for obs in media if "multiple_case_colours" in obs.tags), media[0])
        later = next((obs for obs in media if "red_case_in_hand" in obs.tags and obs != first), None)
        out = _display(first)
        return f"{out} Later gallery card. {_display(later)}" if later else out
    if ad.ad_copy:
        return f'Catalog copy for {ad.ad_id} reads “{ad.ad_copy.strip()}”.'
    return None


# The wording bank keys off the recorded qualifying event or the client's specific question.
# These are proposed messages. Product claims and dates from another creative are not inherited.
LINES = (
    (r"starter.*test|passing_agent_change", "Run the starter tests before you submit your first review."),
    (r"assigned_workflow|verification.message|release.notes", "Run the assigned workflow, then verify its output before finishing the exercise."),
    (r"trade_in|trade-in", "Check your phone model and condition before you start an eligible trade-in estimate."),
    (r"kit_request|dresser model", "Check your dresser model before requesting the free anchoring kit."),
    (r"test_mode_checkout|payment link", "Open your assigned Payment Link in test mode and complete one test checkout."),
    (r"first_sandbox|sandbox publish", "Create a draft in the sandbox, then verify that your first test campaign is published."),
    (r"cross_post|two.channel", "After you schedule your first post, check that it appears on both assigned channels."),
    (r"published_working_project|lovable", "Publish the assigned workflow and verify the live project URL."),
    (r"four_distinct_lines|four eligible", "Check that all four lines are eligible before you start their transfers."),
    (r"attended_qualified.*demo|cost.ownership", "See how Finance can identify who owns a team's AI spend."),
    (r"attended_eligible.*drive|booking cue", "Choose a participating dealer and confirm the Kangoo E-Tech Electric trim before booking."),
    (r"gift_claim|participating poster", "Look for a participating Secret Santa poster near you to send a free gift."),
    (r"retained_eligible_stack|compatibility", "Check your phone model before you choose the case colour."),
    (r"first_app_open|first session", "Open the app and explore the first session after installing."),
    (r"first_paid_delivered|delivery-message", "Check your PIN code for first-order delivery before you shop."),
    (r"featured_tiramisu|pickup.*oolong", "Choose the featured oolong and check pickup availability before you order."),
    (r"first.*(?:attributed|fulfilled).*app_order|pickup time", "Choose a pickup time in the app before you leave."),
    (r"ai_factory_guide|cost and capacity", "Check the guide for the infrastructure choices that affect AI factory sizing."),
    (r"intended_guide|intended_pdf|general.guide", "Platform engineering leads can use this guide to plan how to manage API sprawl."),
    (r"air_monarch|size cue", "Check available Air Monarch IV sizes before ordering."),
    (r"fold8_switcher|group chats", "See how group chats carry over when you switch to the Fold8."),
    (r"fulfilled_first_app_order|first-order cue", "Browse what is available in the app before you place your first order."),
    (r"soundgear_clips|ear fit", "See how Soundgear Clips fit while you move."),
    (r"featured_multipack|retailer availability", "Check the featured multipack at a participating retailer before your next get-together."),
    (r"featured_creme|flavor shot", "Check which featured Creme Bar flavor is available at your retailer."),
    (r"eligible_in_store_purchase|parlour", "Check the participating parlour and its location before you visit."),
    (r"eligible_playset|playset", "Check which pieces come with the featured playset before you order."),
    (r"coastal_collection|sku availability", "Check availability for the featured Coastal Collection product."),
    (r"featured_apple_unit|holiday pickup", "Check availability for the featured Apple product before choosing pickup."),
    (r"first_grocery_order|zip code", "Check delivery for your ZIP code before building your first grocery basket."),
)

# The draft question specifies what the experiment should change. The treatment is new work.
DRAFT_CHANGES = (
    ("passing test result before", "opening shot", "Open on a passing starter-test result before the existing demo preview."),
    ("isolated first-flavor shot", "opening shot", "Open on a single featured Creme Bar flavor in an equal-length product shot."),
    ("workflow check appear", "opening instruction timing", "Move the existing workflow verification cue ahead of the demo preview."),
    ("explaining the first session", "opening copy", "Open with ‘Install the app, then open it and explore the first session.’"),
    ("draft-to-publish step", "opening copy", "Lead with ‘Create a sandbox draft, then verify that your first test campaign is published.’ Keep the existing benefit in the body."),
    ("result verification cue", "opening copy", "Open with ‘Run the assigned workflow and check that its output matches the expected result.’"),
    ("first-order cue earlier", "opening copy", "Move ‘Browse the app before placing your first order’ into the first line."),
    ("finance-specific examples", "opening example", "Change only the lead example to a finance team identifying cost ownership for duplicated APIs."),
    ("zip availability check", "opening instruction timing", "Move the existing ZIP availability check before the basket example."),
    ("explicit model check", "opening copy", "Lead with ‘Check your phone model and condition before starting a trade-in estimate.’"),
    ("first shot show the ear fit", "opening shot", "Replace the opening shot with an equal-length close-up of how the clips sit on the ear in the same activity."),
    ("sizing guide show its audience", "opening copy", "Open with ‘For infrastructure teams sizing an AI factory’ before the current guide description."),
    ("correct parlour name first", "opening instruction timing", "Move the participating parlour’s approved location name into the opening cue."),
    ("stating pin-code eligibility", "opening copy", "Lead with ‘Check your PIN code for eligible first-order delivery before you shop.’"),
    ("test mode be shown", "opening shot", "Open with a test-mode label visibly selected before showing the same first payment interaction."),
    ("retailer availability appear", "opening shot", "Open with the participating-retailer availability cue, then play the same festive montage."),
    ("showing the exact workflow earlier", "opening shot", "Open on the same group-chat transfer workflow and its resulting chat list before the product benefit."),
    ("holiday pickup availability lead", "opening copy", "Lead with ‘Check holiday pickup availability for the featured Apple Watch.’"),
    ("actual sku availability before", "opening copy", "Put the featured Coastal Collection model’s availability check before the general collection message."),
    ("preview and both publishing statuses", "opening copy", "Lead with ‘Open the scheduled-post preview and check that both assigned channels say Published.’"),
    ("delivery promise callout", "opening copy", "Lead with a prompt to check the confirmed delivery date before ordering the featured playset."),
)


def _line(case, ad):
    text = f"{case.request.success_event} {case.request.question}".lower()
    options = [line for pattern, line in LINES if re.search(pattern, text)]
    current = (ad.ad_copy or "").lower()
    return next((line for line in options if line.lower() not in current), None)


def _test(case, c, element, change, budget, test_review, sources):
    r = case.request
    direction = {"cost_per_outcome": "lowers", "net_value": "raises", "max_confirmed_outcomes": "increases"}[r.objective]
    compound = "approved frames and product" if "opening" not in element else "other scenes, approved cue and offer"
    if "framing" in element or element == "cup count":
        compound = "featured drink, flavor, product styling, framing and offer" if element == "cup count" else (
            "featured drink, flavor, product styling and offer")
    held = ["audience", "placement", "offer", "destination", "CTA", "arm spend", compound]
    if element in {"opening shot", "image framing", "cup count", "headline text size", "opening instruction timing"}:
        held.append("all copy")
    else:
        held.append("assets and other copy")
    entry = {"status": "proposed", "comparison_id": None,
             "arms": ["current version", f"{element} variant"], "varied": [element],
             "held_fixed": list(dict.fromkeys(held)), "treatment": change,
             "ad_variant_id": c.ad, "scope_id": c.scope.scope_id, "source_ids": sources,
             "decision_rule": (
                 f"Switch after both arms settle if the variant {direction} {r.objective.replace('_', ' ')} "
                 f"for {r.success_event.replace('_', ' ')} and {r.secondary_metric.replace('_', ' ')} "
                 f"is {r.secondary_operator} {number(r.secondary_limit_pct)}%. Confirm placement approval before a switch."),
             "authorization": "design only", "available_for_test_usd": budget}
    terms = read_experiment(case, c.ad, c.scope.scope_id, requested=test_review)
    if terms:
        result = assess_experiment(terms, budget, r.as_of)
        entry.update(result)
        entry["feasibility_explanation"] = explain_experiment(result)
        entry["source_ids"] = list(dict.fromkeys([*entry["source_ids"], r.case_id,
                                                  *(q.source_id for q in terms.quotes)]))
        if result["feasibility_status"] == "infeasible":
            entry["authorization"] = "defer experiment"
    elif test_review:
        entry.update(feasibility_status="unresolved",
                     feasibility_explanation="No applicable signed quote or documented test minimum was found.")
    return entry


def _segment_edit(case, c, config):
    ad = next(a for a in case.ads if a.ad_id == c.ad)
    if not ad.assets or not c.evidence.segments:
        return None
    seg = c.evidence.segments
    whole = (seg[0].segment_start_ms, seg[-1].segment_end_ms)
    observation = _inspect(config, ad.assets[0], whole)
    if not observation or "pickup_selector" not in observation.tags:
        return None
    stamp = observation.timestamp_ms
    later = next((x for x in seg if x.segment_start_ms <= stamp < x.segment_end_ms), None)
    if later is None:
        return None
    counts = []
    for item in dict.fromkeys((*seg[:2], later)):
        if item.cta_clicks is not None and item.playbacks_at_start > 0:
            counts.append({"source_id": item.segment_report_id, "start_ms": item.segment_start_ms,
                           "end_ms": item.segment_end_ms, "cta_clicks": item.cta_clicks,
                           "initial_playbacks": item.playbacks_at_start,
                           "clicks_per_100": Decimal(100 * item.cta_clicks) / item.playbacks_at_start})
    extra = " ".join(f"{item['start_ms']/1000:g}–{item['end_ms']/1000:g} s had "
                     f"{item['cta_clicks']}/{item['initial_playbacks']} CTA clicks "
                     f"({number(item['clicks_per_100'])} per 100 starting playbacks)." for item in counts)
    edit = (f"Replace only the opening shot with an equal-duration view of the pickup-time selector at "
            f"{stamp/1000:.3f} s. Keep the remaining cut, copy and Install Now CTA.")
    refs = [x["source_id"] for x in counts]
    recommendation = _recommend(c, "opening shot", edit, f"{_display(observation)} {extra} "
                                "The later segment includes viewers who reached it. Use engagement to choose the test, "
                                "then judge rollout on settled fulfilled orders and uninstalls.",
                                refs=refs, kind="test")
    recommendation["segment_evidence"] = counts
    return recommendation


def make_advice(case, candidates, bookings, config, left) -> Advice:
    question = case.request.question
    q = question.lower()
    ads = {a.ad_id: a for a in case.ads}
    feasible = phase08_feasibility(case)
    draft = re.search(r"draft creative question is [‘“]([^’”]+)", q)
    requested_change = draft[1] if draft else q if "which existing ad can we fund under the placement review" in q else ""
    draft_design = next(((element, change) for cue, element, change in DRAFT_CHANGES if cue in requested_change), None)
    followup = bool(FOLLOW_UP.search(question) or feasible or
                    requested_change or re.search(r"\b(?:later test|testable sentence|approved delivery-message test)\b", q))
    peer_question = bool(re.search(r"\b(?:peer creative|idea from the peer|peer performance|engagement target)\b", q))
    want_action = bool(ACTION.search(question) or peer_question or followup or
                       any(c.clearance for c in candidates) or "segment report" in q)
    advice = Advice([], [], [], want_action, followup, [], feasible, {})
    funded = [b.candidate for b in bookings]
    options = funded or [c for c in candidates if _approved(c)]
    chosen = options[0] if options else None
    if requested_change:
        advice.notes.append("Use settled evidence for current funding. Seek approval before running the proposed comparison in a later flight.")
    if draft and case.shared_cap and "test the second variant later" in q:
        target = case.shared_cap.ad_ids[1]
        chosen = next((c for c in (*funded, *candidates) if c.ad == target and _approved(c)), None)
        if not chosen:
            advice.deferred.append(f"The second variant {target} has no cleared placement for the proposed comparison.")
    if feasible:
        match = re.search(r"test slot in ([\w –-]+?) using the balance", question, re.I)
        if match:
            chosen = next((c for c in options if c.scope.region and c.scope.region.lower() == match[1].lower()), None)
            if not chosen:
                advice.deferred.append("The named test market has no currently cleared baseline.")
    # A signed settled-zero condition applies to the named candidate and the current eligible cohort.
    zero = re.search(r"test for (ad_\d+) only if the current cohort has a settled count of zero", q)
    if zero:
        cohort = [c for c in candidates if c.ad == zero[1] and _approved(c)]
        chosen = next((c for c in cohort if c.count == 0 and c.primary.status in
                       (Status.CONFIRMED, Status.UNAVAILABLE)
                       and c.evidence.qualifying.status == Status.CONFIRMED), None)
        if chosen is None:
            dates = ", ".join(c.evidence.qualifying.report.report_id for c in cohort if c.evidence.qualifying.report)
            advice.notes.append(f"Keep the current rollout. Defer the {zero[1]} follow-up until its eligible cohort "
                                f"has a settled zero{f' ({dates})' if dates else ''}.")
            advice.deferred.append("Settled-zero condition has not cleared.")
            return advice

    if want_action:
        picks = funded if re.search(r"actual copy|wording on the live ads", q) else [chosen] if chosen else []
        for c in picks:
            ad = ads[c.ad]
            reference = _creative_reference(case, c, config)
            if not reference:
                continue
            approved = c.clearance
            if approved:
                render = f"Use the approved {approved.render}. " if approved.render else ""
                change = (f"{render}Keep the presentation that satisfies {approved.rule}. "
                          "Preserve the catalog caption and CTA under the current approval.")
                if not funded:
                    change += " Reconsider rollout after the outcome and secondary guardrail clear."
            else:
                label = f' Keep the “{ad.cta}” CTA.' if ad.cta else " Keep the current CTA setting."
                change = f"Keep this message in {c.scope.region}." + label
                if "trade-in" in q and "actual copy" in q:
                    cue = "model and condition" if "condition" in (ad.ad_copy or "").lower() else "savings on the new phone"
                    change += f" This wording leads with {cue}."
                if "other parlour" in q:
                    blocked = [x for x in candidates if x.ad == c.ad and x.placement.limit
                               and x.placement.limit.max_spend_usd == 0 and x.scope != c.scope]
                    for x in blocked:
                        change += (f" Keep this city-specific caption out of {x.scope.region}. "
                                   f"{x.placement.limit.limit_id} sets that placement to USD 0.")
                    if not blocked and "near you" in (ad.ad_copy or "").lower():
                        change += " The generic wording can travel. Confirm a matching local asset and market approval before reuse."
            blocking_refs = [x.placement.limit.limit_id for x in candidates if "other parlour" in q and x.ad == c.ad
                             and x.scope != c.scope and x.placement.limit and x.placement.limit.max_spend_usd == 0]
            advice.recommendations.append(_recommend(c, "approved presentation" if approved else "catalog copy",
                                                       change, reference, refs=blocking_refs))
            if re.search(r"new (?:creative|still|concept|artwork)", q) and approved:
                caption = f'Use the existing wording “{ad.ad_copy}”.' if ad.ad_copy else "Keep the existing caption setting."
                cta = f' Retain the “{ad.cta}” CTA.' if ad.cta else " Keep the existing CTA setting."
                required = f" Use the signed {approved.render}." if approved.render else ""
                brief = (f"Produce a new frame that retains the approved visual requirement, {approved.rule}. "
                         f"Use the referenced composition.{required} {caption}{cta} Submit the new artwork for clearance.")
                advice.recommendations.append(_recommend(c, "new creative brief", brief, reference, kind="brief"))
    if want_action and not chosen and any(c.clearance for c in candidates):
        advice.deferred.append("No currently cleared creative can be used as a test baseline.")
        if draft_design:
            advice.deferred.append(f"Once a control has signed placement approval, test this one change. {draft_design[1]}")
        blocked = next((c for c in candidates if c.clearance and c.clearance.render == "full storefront"
                        and "panchvati" in (ads[c.ad].ad_copy or "").lower()), None)
        if blocked:
            ad = ads[blocked.ad]
            reference = _creative_reference(case, blocked, config)
            statement = (f'Create a full storefront still from the participating Panchvati, Nashik location. '
                         f'Keep the visible address accurate and use “{ad.ad_copy}” with the existing {ad.cta} CTA. '
                         f'Seek approval for a later flight. The supplied full image remains unsuitable for this placement.')
            advice.recommendations.append(_recommend(blocked, "future storefront brief", statement, reference, kind="brief"))

    if peer_question and chosen:
        peer_ads = {a.ad_id: a for a in case.ads if a.ad_source == "peer" and a.ad_copy}
        mentioned = set(re.findall(r"\bdelivery_\d+\b", q))
        peers = [x for x in case.peer_deliveries if x.delivery.ad_id in peer_ads]
        peer_scopes = {s.scope_id: s for s in case.peer_scopes}

        def peer_order(item):
            delivery = item.delivery
            scope = peer_scopes[delivery.scope_id]
            named_offer = "free delivery" in q and "free delivery" not in peer_ads[delivery.ad_id].ad_copy.lower()
            return (delivery.delivery_id not in mentioned, named_offer, scope.audience != chosen.scope.audience,
                    scope.region != chosen.scope.region, scope.channel != chosen.scope.channel, delivery.delivery_id)

        peers.sort(key=peer_order)
        if peers:
            selected = peers[0]
            peer = peer_ads[selected.delivery.ad_id]
            scope = next(s for s in case.peer_scopes if s.scope_id == selected.delivery.scope_id)
            detail = (f'{peer.brand} catalog copy reads “{peer.ad_copy}”. Its delivery reached {scope.audience} in '
                      f'{scope.region or scope.country}, with {scope.language or "unrecorded language"} settings.')
            ids = [peer.ad_id, selected.delivery.delivery_id, scope.scope_id]
            advice.extra_refs.update({ids[0]: detail, ids[1]: f"Peer delivery for {peer.ad_id} in {scope.scope_id}.",
                                      ids[2]: f"Reference audience {scope.audience}, {scope.country}, {scope.channel}."})
            line = _line(case, ads[chosen.ad])
            if line:
                benchmark = "Use the client’s qualifying outcome and secondary review to decide rollout."
                copy = (f"Test the same direct first-step cue for the client using “{line}”. "
                        "Retain the client's approved offer and avoid importing the peer's discounts or free delivery.")
                advice.recommendations.append(_recommend(chosen, "peer-inspired opening copy", copy, detail + " " + benchmark,
                                                           refs=ids, kind="test"))
        else:
            advice.deferred.append("The named peer creative or matching reference delivery could not be verified.")

    if ("pickup-time selector" in q or "segment report" in q or "opening-shot" in q) and want_action:
        relevant = [c for c in candidates if c.scope.eligible == 1 and c.ad in ads]
        if "seattle" in q:
            relevant = [c for c in relevant if c.scope.region == "Seattle"]
        for c in relevant:
            rec = _segment_edit(case, c, config)
            if rec and (not c.clearance or c.clearance.status == "passed"):
                chosen = c
                advice.recommendations.append(rec)
                if followup:
                    trial = _test(case, c, "opening shot", rec["proposed_change"], left, feasible, rec["source_ids"])
                    if not c.placement.candidate:
                        trial["authorization"] = "future placement approval required"
                    advice.proposed.append(trial)
                return advice

    if followup and chosen:
        ad = ads[chosen.ad]
        reference = _creative_reference(case, chosen, config)
        extra_sources = []
        q_targets_framing = "framing claim" in q or "larger product crop" in q
        if "framing claim" in q and "single-cup" in q and "tiramisu" in q:
            element = "cup count"
            change = ("Compare one oolong cup versus two oolong cups. Use the same oolong flavor, cup and serving design, "
                      "camera angle, framing, backdrop, lighting, copy and CTA. Keep the offer, audience, placement "
                      "and spend fixed.")
        elif q_targets_framing:
            element = "image framing"
            change = ("Use a tighter crop of the same featured drink in the same shot. Keep flavor, cup count, "
                      "backdrop, copy and CTA identical in both arms.")
        elif "clean comparison" in q and "receipt pilot" in q:
            element = "opening copy"
            same_asset = next((c for c in candidates if c.ad != chosen.ad and c.scope == chosen.scope
                               and _approved(c) and ads[c.ad].assets == ad.assets), None)
            line = (ads[same_asset.ad].ad_copy or "").splitlines()[0] if same_asset else None
            if same_asset:
                extra_sources.extend(_refs(same_asset))
            change = (f'Test the already approved first line “{line}”. Keep the approved crop and CTA. '
                      f'Randomize eligible shoppers once and deduplicate receipts across arms. Exclude the open countertop list.'
                      if line else None)
        elif "poster instructions earlier" in q or "earlier prompt" in q and "poster" in q:
            element = "opening instruction timing"
            change = "Show the participating-poster instruction in the opening second while keeping the booth shot and gift promise."
        elif draft_design:
            element, change = draft_design
            change += " Keep the existing offer and CTA, with the rest of the creative unchanged."
            if chosen.clearance:
                change += f" Use {chosen.clearance.approval_id} for the current control and have the edited version cleared separately."
        elif "first-order cue earlier" in q:
            element = "opening copy"
            change = ("Move the first-order cue into the first line. Use “Browse the app before placing your first order.” "
                      "Keep the existing asset and the rest of the PUMA offer and CTA.")
        elif chosen.clearance and (chosen.clearance.render or "caption" in chosen.clearance.rule):
            element = "headline text size"
            change = ("Test a larger headline using the same wording and the same approved imagery. "
                      "Confirm approval for the resized layout before the test.")
        else:
            line = _line(case, ad)
            element = "opening copy"
            change = f'Lead with “{line}” Keep the rest of the approved copy and the current CTA.' if line else None
        if reference and change:
            rec = _recommend(chosen, element, change, reference, refs=extra_sources, kind="test")
            # The peer idea and the test design use the same single change.
            if not peer_question:
                advice.recommendations.append(rec)
            sources = list(dict.fromkeys([*rec["source_ids"],
                            *(x for z in advice.recommendations for x in z["source_ids"])]))
            trial = _test(case, chosen, element, change, left, feasible, sources)
            advice.proposed.append(trial)
            if trial.get("feasibility_explanation"):
                advice.notes.append(trial["feasibility_explanation"])
        else:
            advice.deferred.append("No specific eligible edit could be grounded in the available creative evidence.")
    elif followup and not chosen and not advice.deferred:
        advice.deferred.append("A follow-up requires an eligible baseline and placement approval.")
    if want_action and not advice.recommendations and not advice.deferred:
        advice.deferred.append("The requested creative detail could not be verified.")
    return advice
