"""Replay placement gate claims against cutoff records and independently sum audited arms."""

from decimal import Decimal
from dataclasses import replace
import json

from campaign.creative_clearance import review_creative
from campaign.decision_evidence import bounded_audits, reconcile
from campaign.output import encode


def serialized(value):
    return json.loads(encode(value), parse_float=Decimal)


class CurrentGates:
    def __init__(self, engine, case_id):
        case = engine.get_case_evidence(case_id)
        self.case = case
        self.pools = reconcile(case)
        self.bounds = bounded_audits(case)
        placements = {(p.ad_id, p.scope_id): p for p in case.placements}
        self.clearance = {d.delivery.delivery_id: review_creative(
            case, d, placements[(d.delivery.ad_id, d.delivery.scope_id)], engine.config)
            for d in case.deliveries}

    def validate_placement(self, key, obj, limits, pair, allowed, required):
        result = self.clearance[key]
        if obj.get("creative_clearance") != serialized(result):
            raise ValueError(f"{key} creative clearance differs from the active approval or served window")
        if result is not None:
            source = result.approval_id
            if source != self.case.request.case_id and (pair not in limits or limits[pair].limit_id != source):
                raise ValueError(f"{key} creative clearance uses a noncurrent approval")
            allowed.update(result.segment_ids)
            required.update((*result.segment_ids, source))
        bounds = self.bounds.get(key)
        if obj.get("secondary_bounds") != serialized(bounds):
            raise ValueError(f"{key} incorrect supported worst-case rate or bounded audit assumptions")
        if bounds is not None:
            required.update(bounds.source_ids)
        pool = self.pools.get(key)
        if pool and pool.comparison_id:
            allowed.add(pool.comparison_id)
            required.add(pool.comparison_id)
        return (result is None or result.status == "passed"), bounds

    def verify_pool(self, item, d, raw, verified, check_number):
        """Verify totals from the original delivery and review rows, not planner totals."""
        key = d.delivery_id
        p = self.pools.get(key)
        require_pool = p and p.status == "pooled" and p.delivery_ids[0] == key
        if not require_pool:
            if item.get("pooled_decision") is not None:
                raise ValueError(f"{key} unsupported pooling or wrong representative delivery")
            return
        result = item.get("pooled_decision")
        if not result or result.get("roster") != serialized(p):
            raise ValueError(f"{key} unsupported pooling or incomplete roster")
        cohorts = [raw[i] for i in p.delivery_ids]
        if any((x.ad_id, x.scope_id) != (d.ad_id, d.scope_id) for x, _, _, _ in cohorts):
            raise ValueError(f"{key} pooling outside its placement")
        if any(not ok or not outcome or not review for _, outcome, review, ok in cohorts):
            raise ValueError(f"{key} unsupported pooling of nonmature evidence")
        spend = sum(x.spend_usd for x, _, _, _ in cohorts)
        count = sum(outcome.count for _, outcome, _, _ in cohorts)
        failures = sum(review.numerator for _, _, review, _ in cohorts)
        population = sum(review.denominator for _, _, review, _ in cohorts)
        if count <= 0 or spend <= 0 or population <= 0:
            raise ValueError(f"{key} empty pooled cohort")
        r = self.case.request
        passes = (100 * failures <= r.secondary_limit_pct * population if r.secondary_operator == "<="
                  else 100 * failures >= r.secondary_limit_pct * population)
        primary, review = result["primary"], result["secondary"]
        if (primary["name"], primary["status"], primary["unit"], primary["source_ids"]) != (
                r.objective, "confirmed", "USD", [*p.delivery_ids, *p.outcome_ids, p.comparison_id]):
            raise ValueError(f"{key} invalid pooled primary evidence")
        if (review["name"], review["operator"], review["status"], review["unit"], review["source_ids"]) != (
                r.secondary_metric, r.secondary_operator, "confirmed", "percent", list(p.review_ids)):
            raise ValueError(f"{key} invalid pooled secondary evidence")
        check_number(primary["value"], spend / count, f"{key} pooled cost")
        rate = Decimal(failures * 100) / population
        check_number(review["value"], rate, f"{key} pooled rate")
        check_number(review["numerator"], failures, f"{key} pooled numerator")
        check_number(review["denominator"], population, f"{key} pooled denominator")
        check_number(review["limit"], r.secondary_limit_pct, f"{key} pooled limit")
        check_number(review["margin_pp"], (r.secondary_limit_pct - rate if r.secondary_operator == "<="
                                            else rate - r.secondary_limit_pct), f"{key} pooled margin")
        if review["meets_limit"] is not passes:
            raise ValueError(f"{key} incorrect pooled limit result")
        verified[(d.ad_id, d.scope_id)] = (passes, count, replace(d, spend_usd=spend))
