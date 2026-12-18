"""Phase 05 coverage signals derived from plan traces and published evidence."""

from collections import Counter

from .api import EvidenceEngine
from .planner import Plan
from .records import Request

# Signals can overlap. They describe specific remaining work after the current plan.
GAP_DESCRIPTIONS = {
    "creative_clearance": "Current terms depend on the actual crop, footage, copy, or another creative approval.",
    "assignment_reconciliation": "Multiple delivery blocks share a placement; the planner cannot authorize pooling.",
    "bounded_secondary": "A fixed review cohort has unresolved observations and needs an authorization bound.",
    "pending_or_missing_eligible_evidence": "An otherwise structurally eligible scope or cohort has missing, unsettled, or partial evidence.",
    "provisional_approval": "An otherwise structurally eligible candidate has no final approval in the selected record.",
    "other_authorization": "A recognized material rule could not be interpreted.",
    "completed_comparison": "Published assignment evidence is present, but the plan omits the completed-arm finding.",
    "creative_or_media": "The question or authorization context calls for copy, creative, peer, or served-media inspection.",
    "test_design_or_followup": "A proposed comparison, follow-up, or decision rule needs an explicit response.",
    "test_cost_or_timing": "Test-specific prices, fees, audience capacity, dates, or reporting windows need a feasibility result.",
    "test_zero_condition": "Whether a follow-up is appropriate depends on distinguishing a settled zero from an unresolved count.",
    "benchmark_question": "A named reference or benchmark needs a comparability assessment and an explicit decision explanation.",
    "funnel_or_comparison_question": "A separate client question asks about a funnel, metric reconciliation, or comparative breakdown.",
}
GATE_GAPS = {"creative_clearance", "assignment_reconciliation", "bounded_secondary", "other_authorization"}


def cohort_findings(engine: EvidenceEngine, request: Request, plan: Plan) -> dict:
    trace = plan.trace
    rules = trace["requirements"]
    creative = trace["creative_analysis"]
    candidates = trace["candidates"]
    eligible = [c for c in candidates if c["structural_eligibility"]]
    gaps = set()
    clearances = {f"{c['ad_id']}/{c['scope']['scope_id']}": c["clearance"] for c in eligible if c["clearance"]}
    pooling = trace["arm_reconciliation"]
    bounded = {c["delivery_id"]: c["bounds"] for c in eligible if c["bounds"]}
    if any(item["status"] == "unverified" for item in clearances.values()):
        gaps.add("creative_clearance")
    if any(item.status == "unverified" for item in pooling.values()):
        gaps.add("assignment_reconciliation")
    if "bounded analysis of unresolved observations" in rules.advanced:
        gaps.add("bounded_secondary")
    if set(rules.advanced) - {"creative clearance", "multi-delivery assignment audit",
                              "bounded analysis of unresolved observations"}:
        gaps.add("other_authorization")
    if (any(any(reason.startswith(("qualifying_", "secondary_")) and reason != "secondary_failed"
                for reason in c["restrictions"]) for c in eligible if c["delivery_id"] not in bounded)
            or any("cannot substantiate an eligible booking" in warning for warning in trace["warnings"])):
        gaps.add("pending_or_missing_eligible_evidence")
    if any("approval_not_final" in c["restrictions"] for c in eligible):
        gaps.add("provisional_approval")
    if any(c["evidence"]["assignments"] for c in candidates) and not creative["completed"]:
        gaps.add("completed_comparison")
    if creative["requested"] and not creative["recommendations"] and not any(
            "Settled-zero condition" in reason for reason in creative["deferred"]):
        gaps.add("creative_or_media")
    if creative["followup_requested"] and not creative["proposed"] and not any(
            "Settled-zero condition" in reason for reason in creative["deferred"]):
        gaps.add("test_design_or_followup")
    feasibility = creative["proposed"][0] if creative["proposed"] else {}
    if creative["phase08"] and feasibility.get("feasibility_status") in (None, "unresolved"):
        gaps.add("test_cost_or_timing")
    gaps.update(kind for kind, answer in trace["question_findings"].items() if not answer["resolved"])

    # Hand back record IDs and restrictions for every zero-spend case, including unresolved holds.
    spent = bool(trace["bookings"])
    hold = None
    if not spent:
        scopes = engine.archive.by_case[request.case_id]
        unresolved_placement = any(
            ("creative_unverified" in c["restrictions"] or "pooling_unverified" in c["restrictions"])
            and "creative_failed" not in c["restrictions"] for c in trace["funding_options"])
        legitimate = not rules.advanced and not unresolved_placement and trace["validation"]["passed"]
        hold = {
            "status": "supported" if legitimate else "unresolved",
            "budget_usd": request.budget_usd,
            "authorization_gaps": sorted(GATE_GAPS & gaps) if not legitimate else [],
            "scope_caps": {s.scope_id: s.max_spend_usd for s in scopes},
            "sources": [request.case_id, *[s.scope_id for s in scopes]],
            "candidates": [],
        }
        options = {item["delivery_id"]: item for item in trace["funding_options"]}
        for c in eligible or candidates:
            limit = c["placement"]["limit"]
            records = [c["delivery_id"], *c["primary"]["source_ids"],
                       *c["secondary"]["source_ids"], *(c["audit"]["source_ids"] if c["audit"] else [])]
            if limit:
                records.append(limit["limit_id"])
            hold["candidates"].append(dict(
                ad_id=c["ad_id"], scope_id=c["scope"]["scope_id"],
                reasons=options.get(c["delivery_id"], c)["restrictions"],
                sources=list(dict.fromkeys([*records, *(c["clearance"]["segment_ids"] if c["clearance"] else ()),
                                            *([c["clearance"]["approval_id"]] if c["clearance"] else [])])),
                numerator=c["secondary"]["numerator"], denominator=c["secondary"]["denominator"],
                operator=c["secondary"]["operator"], limit=c["secondary"]["limit"],
                extra_audit=c["audit"],
                projected_net_usd=c["projected_net"]["net_usd"] if c["projected_net"] else None,
            ))
    outstanding_reports = []
    for c in eligible:
        if c["delivery_id"] in bounded:
            continue
        for kind in ("qualifying", "secondary"):
            record = c["evidence"][kind]
            if record["status"] != "confirmed":
                source = record["report"] or {}
                outstanding_reports.append({"delivery_id": c["delivery_id"], "population": kind,
                                            "missing_or_unsettled_source": source.get("report_id"),
                                            "settles_on": source.get("settles_on"),
                                            "latest_status": record["status"],
                                            "as_of": request.as_of, "deadline": request.decision_deadline,
                                            "resolution": "A matching cohort report with a final count and completed window."})
    return {
        "clearance": clearances, "pool_checks": pooling, "bounded_audits": bounded,
        "outstanding_reports": outstanding_reports,
        "creative_coverage": {"requested": creative["requested"],
                              "recommendations": len(creative["recommendations"]),
                              "analyzed_comparisons": len(creative["completed"]),
                              "followup_requested": creative["followup_requested"],
                              "proposed_comparisons": len(creative["proposed"]),
                              "deferred": creative["deferred"],
                              "phase08": creative["phase08"],
                              "feasibility_status": feasibility.get("feasibility_status"),
                              "experiment": ({k: feasibility[k] for k in
                                               ("estimated_cost_usd", "available_for_test_usd", "fits_budget",
                                                "fits_deadline", "feasibility_status", "selected_slot", "evaluated_slot",
                                                "experiment_options", "feasibility_scope", "feasibility_explanation")
                                               if k in feasibility} if creative["phase08"] else None)},
        "objective": request.objective, "generated": True, "gaps": sorted(gaps),
        "planner_unfinished": list(trace["unfinished"]), "hold": hold,
        "rollout_spent": spent, "unallocated_budget_usd": trace["unallocated_budget_usd"],
        "budget_and_audit_features": {
            "booking_mode": rules.terms.mode,
            "separate_live_mode_audit": rules.terms.live_check,
            "minimum_confirmed": rules.minimum,
            "shared_cap": trace["shared_cap"] is not None,
            "excluded_source_reasons": dict(Counter(x.reason for x in trace["excluded_sources"])),
            "signed_unit_terms": any(x.kind in ("credits_included", "reservation_unit")
                                     for x in rules.terms.facts),
        },
    }


def summarize_findings(engine: EvidenceEngine, findings: dict, failures: dict, checks: dict) -> dict:
    overall = Counter(input=len(engine.scored), generated=0, execution_errors=0, planner_validation_failed=0,
                      planner_validation_passed=0, funded=0, supported_holds=0, unresolved_holds=0,
                      cases_with_identified_gaps=0, authorization_gap_cases=0)
    objectives = {r.objective: Counter({k: 0 for k in overall}) for r in engine.scored.values()}
    gaps = {k: {"count": 0, "by_objective": {o: 0 for o in objectives}, "case_ids": [], "reason": description}
            for k, description in GAP_DESCRIPTIONS.items()}
    for key, r in engine.scored.items():
        group = objectives[r.objective]
        group["input"] += 1
        if key in failures:
            group["execution_errors"] += 1
            continue
        case = findings[key]
        group["generated"] += 1
        group["planner_validation_failed" if key in checks else "planner_validation_passed"] += 1
        if case["hold"]:
            status = case["hold"]["status"]
            group[f"{status}_holds"] += 1
        else:
            group["funded"] += 1
        group["cases_with_identified_gaps"] += bool(case["gaps"])
        group["authorization_gap_cases"] += bool(GATE_GAPS.intersection(case["gaps"]))
        for name in case["gaps"]:
            gap = gaps[name]
            gap["count"] += 1
            gap["by_objective"][r.objective] += 1
            gap["case_ids"].append(key)
    for name in overall:
        overall[name] = sum(group[name] for group in objectives.values())
    features = Counter()
    creative_coverage = Counter()
    for case in findings.values():
        creative = case["creative_coverage"]
        creative_coverage["creative_requests"] += creative["requested"]
        creative_coverage["cases_with_creative_recommendations"] += bool(creative["recommendations"])
        creative_coverage["creative_entries"] += creative["recommendations"]
        creative_coverage["cases_with_analyzed_comparison"] += bool(creative["analyzed_comparisons"])
        creative_coverage["analyzed_comparisons"] += creative["analyzed_comparisons"]
        creative_coverage["followup_requests"] += creative["followup_requested"]
        creative_coverage["proposed_comparisons"] += creative["proposed_comparisons"]
        creative_coverage["phase08_feasibility_cases"] += creative["phase08"]
        if creative["phase08"]:
            creative_coverage[f"feasibility_{creative['feasibility_status'] or 'unresolved'}"] += 1
        creative_coverage["settled_zero_deferrals"] += any(
            "Settled-zero condition" in reason for reason in creative["deferred"])
        details = case["budget_and_audit_features"]
        features[details["booking_mode"]] += 1
        features["case_with_creative_clearance_checked"] += bool(case["clearance"])
        features["case_with_pooling_verified"] += any(p.status == "pooled" for p in case["pool_checks"].values())
        features["case_with_bounded_audit"] += bool(case["bounded_audits"])
        for feature in ("separate_live_mode_audit", "minimum_confirmed", "shared_cap", "signed_unit_terms"):
            features[feature] += bool(details[feature])
        for reason in details["excluded_source_reasons"]:
            features["case_with_" + reason] += 1
    return {
        **dict(overall), "by_objective": {o: dict(g) for o, g in objectives.items()},
        "planner_validation_errors": checks, "gap_categories": gaps,
        "budget_and_evidence_features": dict(features),
        "creative_coverage": dict(creative_coverage),
        "gap_counting_method": "Overlapping unresolved evidence and identified unanswered questions.",
    }
