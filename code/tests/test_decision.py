"""Metric boundaries, release regressions and deliberate output corruptions."""

from dataclasses import replace
from datetime import date
from decimal import Decimal as D
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from campaign import EvidenceEngine, Status, plan_case
from campaign.decision import allocate, assess, attribution_hours, requirements
from campaign.metrics import (combined_counts, conversion_rate, cost_per_outcome, ctr,
                              margin, net_value, outcomes_per_100_usd, secondary_metric)
from campaign.output import HEADER, encode, write_samples
from campaign.records import Observation, Secondary
from evaluation.main import validate_row


def review(n, d, op="<=", limit="8", status=Status.CONFIRMED):
    report = Secondary("ref", "delivery", "audit", n, d, 3, date(2026, 1, 10), None)
    return secondary_metric(Observation(status, report, "test"), "audit", op, D(limit))


class MetricTests(unittest.TestCase):
    def test_equal_ceiling(self):
        self.assertIs(review(2, 25).meets_limit, True)

    def test_equal_floor(self):
        self.assertIs(review(47, 50, ">=", "94").meets_limit, True)

    def test_above_ceiling_before_rounding(self):
        result = review(80001, 1000000)
        self.assertEqual(round(result.value, 2), 8)
        self.assertIs(result.meets_limit, False)
        self.assertLess(result.margin_pp, 0)

    def test_below_floor_before_rounding(self):
        self.assertIs(review(939999, 1000000, ">=", "94").meets_limit, False)

    def test_zero(self):
        result = review(0, 30)
        self.assertEqual(result.value, 0)
        self.assertIs(result.meets_limit, True)
        self.assertEqual(result.status, Status.CONFIRMED)

    def test_pending(self):
        result = review(None, 30, status=Status.PENDING)
        self.assertIsNone(result.value)
        self.assertIsNone(result.meets_limit)
        self.assertEqual(result.status, Status.PENDING)

    def test_zero_denominators(self):
        result = review(0, 0)
        self.assertIsNone(result.value)
        self.assertIsNone(result.meets_limit)
        self.assertEqual(result.status, Status.UNAVAILABLE)
        self.assertIsNone(cost_per_outcome(D(10), 0))
        self.assertIsNone(ctr(0, 0))
        self.assertIsNone(conversion_rate(0, 0))
        self.assertIsNone(outcomes_per_100_usd(1, D(0)))

    def test_missing(self):
        result = secondary_metric(Observation(Status.UNAVAILABLE, None, "missing"), "audit", "<=", D(8))
        self.assertIsNone(result.numerator)
        self.assertIsNone(result.meets_limit)
        self.assertIsNone(result.value)
        self.assertEqual(result.source_ids, ())

    def test_partial_window_and_projected(self):
        for state in (Status.PARTIAL, Status.PROJECTED):
            result = review(1, 20, status=state)
            self.assertIsNone(result.meets_limit)
            self.assertEqual(result.status, state)
            self.assertEqual(result.value, 5)

    def test_financial_and_funnel(self):
        self.assertEqual(net_value(4, D("9.20"), D(25), D("0.55")), D("9.60"))
        self.assertIsNone(net_value(2, None, D(10)))
        self.assertEqual(net_value(0, D(10), D(5)), -5)
        self.assertEqual(ctr(9, 200), D("4.5"))
        self.assertEqual(conversion_rate(3, 12), 25)
        self.assertEqual(outcomes_per_100_usd(3, D("7.50")), 40)
        self.assertEqual(margin(D("94.25"), ">=", D(94)), D(".25"))
        self.assertIsNone(margin(None, "<=", D(10)))

    def test_weighted_pooling_and_repeated_delivery(self):
        self.assertEqual(combined_counts([("a", 51, 18), ("b", 54, 19)]), (105, 37))
        with self.assertRaises(ValueError):
            combined_counts([("a", 51, 18), ("a", 51, 18)])

    def test_open_attribution_window(self):
        self.assertEqual(attribution_hours("Activate within seven days."), 168)
        self.assertEqual(attribution_hours("Deliver within 48 hours."), 48)
        self.assertEqual(attribution_hours("Install within 24 hours, pay within 48 hours of that install."), 72)

    def test_encoding_guards(self):
        for v in (float("nan"), float("inf"), D("NaN")):
            with self.assertRaises(ValueError):
                encode([{"value": v}])
        with self.assertRaises(ValueError):
            write_samples(Path("output.csv"), [])


class PlanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = EvidenceEngine()
        cls.plans = {k: plan_case(k, cls.engine) for k in cls.engine.samples}

    def check_booking(self, key, amounts, left):
        plan = self.plans[key]
        self.assertTrue(plan.trace["validation"]["passed"], plan.trace["validation"])
        self.assertEqual(D(plan.row["unallocated_budget_usd"]), left)
        self.assertEqual([(b["ad_id"], b["scope_id"], b["amount_usd"])
                          for b in plan.trace["bookings"]], amounts)
        return {x["delivery_id"]: x for x in plan.trace["candidates"]}

    def test_ikea(self):
        rows = self.check_booking("case_02", [("ad_05", "scope_54", 77), ("ad_04", "scope_40", 77)], 17)
        self.assertEqual(rows["delivery_20"]["evidence"]["qualifying"]["report"]["count"], 30)
        self.assertFalse(rows["delivery_20"]["structural_eligibility"])
        self.assertEqual(rows["delivery_06"]["primary"]["value"], D(52) / 19)
        self.assertEqual(rows["delivery_16"]["secondary"]["value"], 5)
        self.assertIn("delivery_20", self.plans["case_02"].row["rationale"])

    def test_starbucks(self):
        rows = self.check_booking("case_01", [("ad_13", "scope_29", 110), ("ad_12", "scope_110", 55)], 15)
        for key, cost, percent in [("delivery_01", 6, 12), ("delivery_02", 9, 4)]:
            self.assertEqual(rows[key]["primary"]["value"], cost)
            self.assertEqual(rows[key]["secondary"]["value"], percent)
        self.assertIsNone(rows["delivery_04"]["secondary"]["meets_limit"])
        self.assertFalse(rows["delivery_01"]["funding_eligible"])
        self.assertTrue(self.plans["case_01"].trace["creative_analysis"]["completed"])
        self.assertTrue(self.plans["case_01"].trace["creative_analysis"]["proposed"])

    def test_stripe(self):
        rows = self.check_booking("case_24", [("ad_107", "scope_38", 84), ("ad_108", "scope_66", 93)], 0)
        self.assertEqual(rows["delivery_390"]["secondary"]["value"], 0)
        for key in ("delivery_391", "delivery_399"):
            self.assertIsNone(rows[key]["secondary"]["numerator"])
            self.assertFalse(rows[key]["funding_eligible"])

    def test_lovable(self):
        rows = self.check_booking("case_25", [("ad_113", "scope_94", 65)], 106)
        m = rows["delivery_414"]["secondary"]
        self.assertEqual((m["numerator"], m["denominator"], m["value"], m["limit"]), (47, 50, 94, 94))
        self.assertIs(m["meets_limit"], True)
        self.assertIn("92%", self.plans["case_25"].row["rationale"])

    def test_ramp_no_buy(self):
        self.check_booking("case_13", [], 200)
        self.assertEqual(self.plans["case_13"].trace["support"], "full")
        self.assertIn("2026-01-20", self.plans["case_13"].row["rationale"])

    def test_early_numeric_primary_cannot_authorize_spend(self):
        case = self.engine.get_case_evidence("case_01")
        case = replace(case, brief=replace(case.brief, text=case.brief.text.replace(
            "within 48 hours", "within 480 hours")))
        rows = assess(case, requirements(case))
        self.assertTrue(all(c.primary.status == Status.PARTIAL and c.primary.value is None
                            and not c.funding_eligible for c in rows))

    def test_cutoff_and_measurement_compatibility(self):
        case = self.engine.get_case_evidence("case_02")
        first = case.deliveries[0]
        for bad in (replace(first.qualifying.report, stage="funnel"),
                    replace(first.qualifying.report, delivery_id="unrelated"),
                    replace(first.qualifying.report, reported_on=date(2027, 1, 1))):
            altered = replace(first, qualifying=replace(first.qualifying, report=bad))
            with self.assertRaises(ValueError):
                assess(replace(case, deliveries=(altered,)), requirements(case))

    def test_red_bull_shared_scope(self):
        self.check_booking("case_16", [("ad_69", "scope_93", 30), ("ad_70", "scope_121", 89),
                                       ("ad_70", "scope_93", 45)], 36)

    def test_revised_snapshot_and_pending_override(self):
        for key, delivery, expected in [("case_164", "delivery_923", 23), ("case_323", "delivery_1061", 13)]:
            rows = json.loads(plan_case(key, self.engine).row["decision_metrics_json"])
            selected = next(i for i in rows if delivery in i["delivery_ids"])
            self.assertEqual(selected["qualifying_outcomes"], expected)
        revised = plan_case("case_189", self.engine)
        item = next(c for c in revised.trace["candidates"] if c["delivery_id"] == "delivery_947")
        self.assertEqual(item["secondary"]["status"], Status.PENDING)
        self.assertFalse(item["funding_eligible"])

    def test_shared_limit_and_blocked_creative_hold(self):
        plan = plan_case("case_221", self.engine)
        self.assertEqual(sum(b["amount_usd"] for b in plan.trace["bookings"]), 115)
        result = plan_case("case_639", self.engine)
        self.assertEqual(result.row["allocations_json"], "[]")
        self.assertTrue(result.trace["validation"]["passed"])
        self.assertEqual({c["clearance"]["status"] for c in result.trace["candidates"] if c["clearance"]}, {"failed"})

    def test_capacity_and_deterministic_tie_breaking(self):
        case = self.engine.get_case_evidence("case_01")
        places = tuple(replace(p, limit=replace(p.limit, remaining_capacity=2)) if p.limit else p
                       for p in case.placements)
        case = replace(case, placements=places)
        options = assess(case, requirements(case))
        bookings, left = allocate(case, options)
        self.assertEqual([x.amount for x in bookings], [110, 18])
        self.assertEqual(left, 52)
        tied = [replace(c, evidence=replace(c.evidence, delivery=replace(
            c.evidence.delivery, spend_usd=D(c.count) * 5))) for c in options if c.funding_eligible]
        self.assertEqual(allocate(case, tied), allocate(case, tied[::-1]))
        self.assertEqual(allocate(case, tied)[0][0].candidate.ad, "ad_12")

    def test_all_rows_and_traces(self):
        self.assertEqual(len(self.plans), 37)
        for key, plan in self.plans.items():
            self.assertEqual(tuple(plan.row), HEADER)
            self.assertEqual(validate_row(self.engine, key, plan.row), [])
            self.assertEqual(plan.trace["runtime_usage"]["calls"], 0)
            self.assertTrue(plan.trace["sources"])
            self.assertTrue(plan.trace["candidates"])
            for field in HEADER:
                if field.endswith("_json"):
                    self.assertTrue(all(isinstance(x, dict) for x in json.loads(plan.row[field])))
                    self.assertNotIn("\n", plan.row[field])

    def test_validator_rejects_corruption(self):
        original = self.plans["case_16"].row
        def check(row):
            errors = validate_row(self.engine, "case_16", row)
            self.assertTrue(errors and "case_16" in errors[0], row["allocations_json"])
        for field, value in [("case_id", "unknown"), ("allocations_json", "{}"),
                             ("unallocated_budget_usd", "35"), ("decision_metrics_json", "[{}]"),
                             ("comparisons_json", "[NaN]"), ("evidence_refs_json", "[]")]:
            check({**original, field: value})
        check(dict(reversed(list(original.items()))))
        for field, change in [
            ("allocations_json", lambda a: a.append(a[0])),
            ("allocations_json", lambda a: a[0].update(allocation_usd=-1)),
            ("allocations_json", lambda a: a[0].update(ad_variant_id="bad")),
            ("allocations_json", lambda a: a[0]["scope"].update(scope_id="bad")),
            ("decision_metrics_json", lambda a: a[0]["primary"].update(value=1000)),
            ("decision_metrics_json", lambda a: a[0]["secondary"].update(meets_limit=True)),
            ("evidence_refs_json", lambda a: a[0].update(source_id="secondary-report_05")),
        ]:
            objects = json.loads(original[field])
            change(objects)
            check({**original, field: encode(objects)})
        for index in (0, 2):
            objects = json.loads(original["allocations_json"])
            objects[index]["allocation_usd"] += 1
            check({**original, "allocations_json": encode(objects), "unallocated_budget_usd": "35"})


if __name__ == "__main__":
    unittest.main()
