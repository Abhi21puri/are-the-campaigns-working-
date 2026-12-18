"""Signed booking regressions and isolated defects in generated rows."""

from dataclasses import replace
from decimal import Decimal as D
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from campaign import EvidenceEngine, plan_case
from campaign.decision import assess, requirements
from campaign.metrics import financials, project, secondary_metric
from campaign.optimization import optimize
from campaign.output import encode
from campaign.records import SharedCap, Status
from campaign.rules import interpret
from evaluation.validation import validate_row


class AdvancedDecisionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = EvidenceEngine()
        cls.plans = {f"case_{n:02}": plan_case(f"case_{n:02}", cls.engine)
                     for n in (1, 3, 12, 13, 16, 25, 26, 27, 35, 36, 59, 221, 247, 293, 382, 429, 442,
                               532, 636, 637, 642)}

    def check(self, case, expected, left):
        plan = self.plans[case]
        self.assertEqual(plan.trace["validation"]["errors"], [])
        bookings = plan.trace["bookings"]
        self.assertEqual([(b["ad_id"], b["scope_id"], b["amount_usd"]) for b in bookings], expected)
        self.assertEqual(plan.trace["unallocated_budget_usd"], left)
        return plan

    def test_target_ceiling_excludes_volume_leader(self):
        p = self.check("case_03", [("ad_06", "scope_76", 73)], 112)
        rationale = p.row["rationale"]
        for text in ("19 outcomes", "4/23", "at most 1 late", "1/24", "Twin Cities has a USD 0"):
            self.assertIn(text, rationale)
        self.assertEqual(p.trace["request"].objective, "max_confirmed_outcomes")

    def test_barnes_and_noble_efficiency_beats_total_value(self):
        p = self.check("case_12", [("ad_53", "scope_101", 75), ("ad_53", "scope_46", 50)], 0)
        m, n = [next(x["historical"] for x in p.trace["candidates"] if x["delivery_id"] == b["delivery_id"])
                for b in p.trace["bookings"]]
        self.assertEqual((m["net_usd"], n["net_usd"]), (329, 343))
        self.assertEqual((m["net_per_dollar"], n["net_per_dollar"]), (D(329)/61, D(343)/73))

    def test_bose_reversal_and_market_limits(self):
        p = self.check("case_27", [("ad_124", "scope_26", 84), ("ad_123", "scope_07", 86)], 27)
        for key, net, reduced in (("delivery_438", 620, 578), ("delivery_446", 536, 494)):
            c = next(x for x in p.trace["candidates"] if x["delivery_id"] == key)
            self.assertIsNone(c["placement"]["limit"])
            self.assertEqual((c["historical"]["net_usd"], c["historical"]["net_after_one_reversal_usd"]),
                             (net, reduced))

    def test_collective_scope_and_individual_ad_cap(self):
        p = self.check("case_26", [("ad_120", "scope_70", 25), ("ad_120", "scope_113", 87),
                                   ("ad_117", "scope_70", 50)], 0)
        self.assertEqual(p.trace["bookings"][-1]["scope_room_usd"], 30)
        self.assertEqual(self.plans["case_16"].trace["bookings"][-1]["scope_room_usd"], 0)

    def test_full_hold_and_zero_current_limit(self):
        self.check("case_13", [], 200)
        p = self.check("case_35", [("ad_76", "scope_126", 50)], 20)
        self.assertIn("reopen West Midlands ad_75", p.row["rationale"])

    def test_floor_and_reversal(self):
        p = self.check("case_25", [("ad_113", "scope_94", 65)], 106)
        row = next(x for x in json.loads(p.row["decision_metrics_json"]) if x["ad_variant_id"] == "ad_113"
                   and x["scope"]["scope_id"] == "scope_94")
        self.assertEqual(row["quality_margin"], dict(min_successes=47, count_margin=0, adverse_count=46,
                                                     adverse_pct=92, adverse_passes=False))

    def test_current_cap_and_excluded_approvals(self):
        p = self.check("case_221", [("ad_139", "scope_1396", 75), ("ad_140", "scope_1397", 40)], 15)
        self.assertEqual(p.trace["shared_cap"].amount_usd, 115)
        rules = p.trace["requirements"].terms.facts
        self.assertEqual({(x.status, x.value) for x in rules if x.kind == "shared_cap"},
                         {("current", D(115)), ("superseded", D(138))})
        self.assertIn(("ad-limit_520", "future_effective"),
                      {(x.source_id, x.reason) for x in p.trace["excluded_sources"]})

    def test_whole_block_uses_projected_volume(self):
        p = self.check("case_247", [("ad_132", "scope_451", 107)], 13)
        self.assertEqual(p.trace["bookings"][0]["projection"]["outcomes"], 17)
        self.assertEqual({x["score"] for x in p.trace["optimization"]["alternatives"] if x["score"] is not None}, {0, 12, 17})

    def test_weighted_portfolio_and_local_ceiling(self):
        for key, order, left, combined in [
            ("case_293", [("ad_13", "scope_291", 60), ("ad_12", "scope_292", 60)], 0, (20, 4, 40)),
            ("case_442", [("ad_13", "scope_293", 42), ("ad_12", "scope_294", 58)], 20, (17, 2, 30)),
        ]:
            p = self.check(key, order, left)
            values = p.trace["bookings"][0]["projection"]["combined"]
            self.assertEqual(tuple(values[k] for k in ("outcomes", "numerator", "denominator")), combined)
            self.assertTrue(any(x["rejected"] and len(x["options"]) > 1
                                for x in p.trace["optimization"]["alternatives"]))

    def test_dated_unit_schedule_changes_chosen_ad(self):
        p = self.check("case_36", [("ad_09", "scope_1379", 125)], 0)
        held = next(x for x in p.trace["candidates"] if x["ad_id"] == "ad_11")
        self.assertEqual(held["historical"]["unit_usd"], 25)
        reverse = self.plans["case_532"]
        self.assertEqual(reverse.trace["validation"]["errors"], [])
        self.assertEqual(reverse.trace["bookings"][0]["ad_id"], "ad_11")
        case = self.engine.get_case_evidence("case_36")
        moved = replace(case, request=replace(case.request, as_of=case.request.as_of.replace(day=14)))
        self.assertIn("future contribution schedule", interpret(moved).unresolved)

    def test_prices_and_incentive_are_reservation_only(self):
        p = self.check("case_59", [("ad_101", "scope_340", 135)], 0)
        f = p.trace["bookings"][0]["projection"]["financials"]
        self.assertEqual((f.status.value, f.outcomes, f.gross_usd, f.incentives_usd, f.net_usd),
                         ("projected", 21, D("193.20"), D("11.55"), D("46.65")))
        target = next(x for x in p.trace["candidates"] if x["delivery_id"] == "delivery_832")
        self.assertEqual(target["primary"]["status"], "unavailable")
        self.assertIsNone(target["historical"])

    def test_missing_terms_retain_budget(self):
        case = self.engine.get_case_evidence("case_12")
        case = replace(case, request=replace(case.request, outcome_value_usd=None))
        rules = requirements(case)
        self.assertIn("missing signed contribution", rules.advanced)
        options = assess(case, rules)
        self.assertTrue(all(c.historical is None for c in options))
        self.assertEqual(optimize(case, options, rules.terms)[:2], ([], D(125)))

    def test_two_distinct_quality_gates(self):
        p = self.check("case_382", [("ad_107", "scope_525", 140)], 0)
        selected = next(c for c in p.trace["candidates"] if c["funding_eligible"])
        self.assertEqual(selected["secondary"]["value"], 95)
        self.assertEqual(selected["audit"]["numerator"], 0)
        self.check("case_429", [], 140)

    def test_test_budget_arithmetic(self):
        self.assertIn("USD 10 above the quoted minimum", self.plans["case_636"].row["rationale"])
        self.assertIn("USD 10 short per arm, or USD 20 total", self.plans["case_637"].row["rationale"])

    def test_invalid_rate_counts_do_not_clear(self):
        case = self.engine.get_case_evidence("case_25")
        review = next(x.secondary for x in case.deliveries if x.secondary.status == Status.CONFIRMED)
        op, limit = case.request.secondary_operator, case.request.secondary_limit_pct
        for bad in (-1, review.report.denominator + 1):
            altered = replace(review, report=replace(review.report, numerator=bad))
            metric = secondary_metric(altered, review.report.metric, op, limit)
            self.assertIsNone(metric.meets_limit)
            self.assertEqual(metric.status, Status.UNAVAILABLE)

    def test_financial_boundary_cases(self):
        self.assertIsNone(project(D(100), 5, D(0), whole=True))
        self.assertIsNone(financials(24, None, D(5)))
        log = financials(5, D(2), D(0), D(".5"))
        self.assertIsNone(log.net_per_dollar)
        self.assertEqual(log.net_after_one_reversal_usd, 6)
        self.assertEqual(project(D("1.20"), 10, D(4), whole=True), 3)

    def test_crossing_caps_find_best_feasible_result(self):
        case = self.engine.get_case_evidence("case_26")
        eligible = assess(case, requirements(case))
        keys = [("ad_120", "scope_70"), ("ad_117", "scope_70"), ("ad_120", "scope_113")]
        scope = {s.scope_id: replace(s, max_spend_usd=D(1)) for s in case.eligible_scopes}
        case = replace(case, request=replace(case.request, budget_usd=D(2)),
                       eligible_scopes=tuple(scope.values()),
                       shared_cap=SharedCap("fixture", ("ad_120",), case.request.as_of, D(1)))
        options = []
        for key, efficiency in zip(keys, (11, 10, 9), strict=True):
            c = next(x for x in eligible if x.key == key)
            d = replace(c.evidence.delivery, spend_usd=D(c.count)/efficiency)
            options.append(replace(c, scope=scope[key[1]], max_usd=D(1),
                                   evidence=replace(c.evidence, delivery=d)))
        bookings, left, stats = optimize(case, options, interpret(case))
        self.assertEqual(stats["method"], "residual min-cost flow")
        self.assertEqual([(x.candidate.key, x.amount) for x in bookings], [(k, 1) for k in keys[1:]])
        self.assertEqual(left, 0)
        self.assertEqual(optimize(case, options[::-1], interpret(case))[0], bookings)

    def reject(self, key, field, change, error, balance=None):
        source = self.plans[key].row
        contents = json.loads(source[field])
        change(contents)
        row = {**source, field: encode(contents)}
        if balance is not None:
            row["unallocated_budget_usd"] = balance
        problems = validate_row(self.engine, key, row)
        self.assertTrue(problems, row)
        self.assertIn(error, problems[0])

    def test_reject_shared_cap(self):
        self.reject("case_221", "allocations_json", lambda items: items[1].update(allocation_usd=41),
                    "shared spend", "14")

    def test_reject_indivisible_partial_buy(self):
        self.reject("case_247", "allocations_json", lambda items: items[0].update(allocation_usd=106),
                    "complete signed block", "14")

    def test_reject_wrong_finance_term(self):
        def change(items):
            next(x for x in items if x["delivery_ids"] == ["delivery_832"])["quoted_projection"][
                "financials"]["unit_usd"] = 6.30
        self.reject("case_59", "decision_metrics_json", change, "unit_usd")

    def test_reject_double_incentive(self):
        def change(items):
            next(x for x in items if x["delivery_ids"] == ["delivery_832"])["quoted_projection"][
                "financials"]["net_usd"] = 34.10
        self.reject("case_59", "decision_metrics_json", change, "net_usd")

    def test_reject_future_effective_ad_limit(self):
        def change(items):
            items[0]["allocation_usd"], items[1]["allocation_usd"] = 59, 56
        self.reject("case_221", "allocations_json", change, "at most 55")
        self.reject("case_221", "evidence_refs_json",
                    lambda items: items.append(dict(source_id="ad-limit_520", detail="Future amount")),
                    "invalid evidence")

    def test_reject_floor_changed_to_ceiling(self):
        def change(items):
            next(x for x in items if x["delivery_ids"] == ["delivery_414"])["secondary"]["operator"] = "<="
        self.reject("case_25", "decision_metrics_json", change, "expected published_workflow_verification_rate >=")

    def test_reject_spend_with_zero_current_cap(self):
        self.reject("case_35", "allocations_json",
                    lambda items: items[0].update(ad_variant_id="ad_75"), "at most 0")

    def test_reject_insufficient_outcome_capacity(self):
        engine = EvidenceEngine()
        key = ("scope_110", "ad_12")
        prior = engine.archive.limits[key]
        engine.archive.limits[key] = tuple(replace(x, remaining_capacity=5) for x in prior)
        errors = validate_row(engine, "case_01", self.plans["case_01"].row)
        self.assertTrue(errors and "exceeds capacity 5" in errors[0], errors)

    def test_reject_average_of_percentages(self):
        def change(items):
            for x in items:
                if "booking_projection" in x:
                    x["booking_projection"]["combined"]["rate_pct"] = (100/12 + 100/18)/2
        self.reject("case_442", "decision_metrics_json", change, "combined rate_pct")
