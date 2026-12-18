"""Replay advice sources and comparison arithmetic against verified CSV metrics."""

from decimal import Decimal
import re

from campaign.comparisons import changes_and_controls, groups, summarize_arm, window
from .experiment_checks import verify_experiment


def _score(metric):
    return {name: metric[name] for name in ("spend_usd", "qualifying_outcomes", "primary", "secondary")}


def verify_creative_sections(case, pools, data, left, allowed, required):
    r = case.request
    ads = {a.ad_id: a for a in case.ads}
    scopes = {s.scope_id: s for s in (*case.eligible_scopes, *case.excluded_scopes)}
    items = {d.delivery.delivery_id: d for d in case.deliveries}
    reports = {v.segment_report_id: v for x in case.deliveries for v in x.segments}
    expected = groups(case)
    for peer in case.peer_deliveries:
        d = peer.delivery
        allowed.update((d.ad_id, d.scope_id, d.delivery_id))
    allowed.update(reports)
    allowed.update(a.comparison_id for x in case.deliveries for a in x.assignments)
    metrics = {x["delivery_ids"][0]: x for x in data["decision_metrics_json"]}

    def checked_sources(obj):
        ids = obj.get("source_ids")
        if not isinstance(ids, list) or not ids or not all(isinstance(k, str) and k in allowed for k in ids):
            raise ValueError("creative or comparison cites a source outside eligible evidence at cutoff")
        required.update(ids)
        return set(ids)

    for rec in data["creative_recommendations_json"]:
        ad = ads.get(rec["ad_variant_id"])
        scope = scopes.get(rec["scope_id"])
        if not ad or ad.ad_source != "campaign" or scope is None or scope.eligible != 1:
            raise ValueError("creative recommendation uses a peer, unknown ad or ineligible scope")
        if not rec.get("reference", "").strip() or not rec["proposed_change"].strip():
            raise ValueError("creative recommendation needs an observed reference and an actionable change")
        sources = checked_sources(rec)
        if ad.ad_id not in sources:
            raise ValueError("creative recommendation missing its catalog ad evidence")
        for claim in rec.get("segment_evidence", []):
            record = reports[claim["source_id"]]
            if record.segment_report_id not in sources or items[record.delivery_id].delivery.ad_id != ad.ad_id:
                raise ValueError("segment evidence uses a different creative or is uncited")
            if (claim["start_ms"], claim["end_ms"], claim["cta_clicks"], claim["initial_playbacks"]) != (
                    record.segment_start_ms, record.segment_end_ms, record.cta_clicks, record.playbacks_at_start):
                raise ValueError("incorrect original segment window or engagement counts")
            rate = Decimal(100 * record.cta_clicks) / record.playbacks_at_start
            if abs(rate - Decimal(claim["clicks_per_100"])) > Decimal("0.000000001"):
                raise ValueError("incorrect CTA clicks per 100 starting playbacks")

    analyzed = set()
    proposed = 0
    for test in data["comparisons_json"]:
        sources = checked_sources(test)
        if test["status"] == "proposed":
            proposed += 1
            if (proposed > 1 or test["comparison_id"] is not None or len(test["varied"]) != 1
                    or len(set(test["arms"])) != 2 or not test.get("treatment") or not test["held_fixed"]):
                raise ValueError("proposed comparison must have one change and two unique arms")
            ad, scope = test["ad_variant_id"], test["scope_id"]
            relevant = [x for x in metrics.values() if x["ad_variant_id"] == ad and x["scope"]["scope_id"] == scope]
            if not relevant or scopes[scope].eligible != 1 or ads[ad].ad_source != "campaign":
                raise ValueError("proposed comparison uses an ineligible ad or scope")
            if scopes[scope].max_spend_usd == 0 and test["authorization"] != "future placement approval required":
                raise ValueError("proposed comparison requires clearance of the closed placement")
            if any(x.get("creative_clearance") and x["creative_clearance"]["status"] != "passed" for x in relevant):
                raise ValueError("proposed comparison uses an unapproved creative")
            zero = re.search(r"test for (ad_\d+) only if the current cohort has a settled count of zero",
                             r.question, re.I)
            if zero and (ad != zero[1] or not any(
                    x["qualifying_outcomes"] == 0 and items[x["delivery_ids"][0]].qualifying.status == "confirmed"
                    for x in relevant)):
                raise ValueError("proposed comparison violates the settled zero condition")
            if test["available_for_test_usd"] != left:
                raise ValueError("comparison balance differs from the rollout remainder")
            verify_experiment(case, test, left, sources)
            continue

        key = test["comparison_id"]
        if key in analyzed or key not in expected or key not in sources or not test["finding"].strip():
            raise ValueError("comparison ID or cited assignment is missing, repeated or not visible at cutoff")
        analyzed.add(key)
        arms = expected[key]
        if test["arms"] != list(arms) or [a["arm_id"] for a in test["arm_results"]] != list(arms):
            raise ValueError(f"{key} does not report the recorded arm IDs")
        varied, held = changes_and_controls(arms, scopes, ads)
        checked_summaries = []
        all_sources = {key}
        for result in test["arm_results"]:
            arm = result["arm_id"]
            members = arms[arm]
            metadata = summarize_arm(arm, members, pools, scopes, ads)
            for field, value in metadata.items():
                if result.get(field) != value:
                    raise ValueError(f"{key} {arm} incorrect assignment, pooling basis or language setting")
            delivery_results = []
            for delivery_id, observed in members.items():
                metric = metrics[delivery_id]
                all_sources.update((delivery_id, observed.delivery.ad_id, observed.delivery.scope_id,
                                    *metric["primary"]["source_ids"], *metric["secondary"]["source_ids"],
                                    *(v.segment_report_id for v in observed.segments)))
                delivery_results.append(dict(_score(metric), delivery_id=delivery_id, ad_id=observed.delivery.ad_id,
                                             scope_id=observed.delivery.scope_id, window_ms=window(observed)))
            if result["delivery_results"] != delivery_results:
                raise ValueError(f"{key} {arm} has an incorrect delivery-level result")
            use = metadata["included_delivery_ids"]
            if len(use) > 1:
                metric = metrics[use[0]]["pooled_decision"]
                roster = metric["roster"]
                summary = {"primary": metric["primary"], "secondary": metric["secondary"],
                           "spend_usd": roster["spend_usd"], "qualifying_outcomes": roster["qualifying_outcomes"]}
            else:
                summary = _score(metrics[use[0]]) if use else None
            if result["summary"] != summary:
                raise ValueError(f"{key} {arm} has an incorrect aggregate result")
            checked_summaries.append(summary)
        if (len(checked_summaries) == 2 and all(x and x["qualifying_outcomes"] is not None
                     and x["primary"]["status"] == "confirmed" for x in checked_summaries)
                and all(a["basis"] in {"single_delivery", "pooled"} for a in test["arm_results"])
                and checked_summaries[0]["spend_usd"] == checked_summaries[1]["spend_usd"]):
            held.append("total arm spend")
        if test["varied"] != varied or test["held_fixed"] != held:
            raise ValueError(f"{key} changed elements or controls do not match the delivery and assignment records")
        if not all_sources.issubset(sources):
            raise ValueError(f"{key} lacks citations to one or both arms' verified records")
    if analyzed != expected.keys():
        raise ValueError("missing completed comparison coverage")
