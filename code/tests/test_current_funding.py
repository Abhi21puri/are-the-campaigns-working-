"""Verify current funding evidence and deliberate tampering in the evaluator."""

from dataclasses import replace
from decimal import Decimal
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from campaign import EvidenceEngine, plan_case
from campaign.decision_evidence import bounded_audits
from evaluation.validation import validate_row


class CurrentFundingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = EvidenceEngine()

    def plan(self, key):
        p = plan_case(key, self.engine)
        self.assertEqual(p.trace["validation"]["errors"], [])
        return p

    def test_jbl_same_master_two_distinct_current_approvals(self):
        for key, expected in (("case_71", "ad_200"), ("case_192", "ad_201")):
            p = self.plan(key)
            self.assertEqual([(b["ad_id"], b["amount_usd"]) for b in p.trace["bookings"]], [(expected, 150)])
            results = [row["clearance"] for row in p.trace["candidates"] if row["clearance"]]
            self.assertEqual({x["window_ms"] for x in results}, {(400, 4400), (31700, 35800)})
            self.assertEqual({x["status"] for x in results}, {"passed", "failed"})
            self.assertEqual(len({x["assets"] for x in results}), 1)
        p = self.plan("case_71")
        excluded = {x.source_id: x.reason for x in p.trace["excluded_sources"]}
        self.assertEqual((excluded["ad-limit_815"], excluded["ad-limit_816"]), ("superseded", "future_publication"))

    def reject_metric(self, key, where, change, message):
        row = self.plan(key).row
        metrics = json.loads(row["decision_metrics_json"])
        change(next(x for x in metrics if where(x)))
        invalid = {**row, "decision_metrics_json": json.dumps(metrics)}
        self.assertIn(message, validate_row(self.engine, key, invalid)[0])

    def test_evaluator_rejects_future_clearance(self):
        self.reject_metric("case_71", lambda x: x["ad_variant_id"] == "ad_200",
                           lambda x: x["creative_clearance"].update(approval_id="ad-limit_816"),
                           "active approval")

    def test_evaluator_rejects_uncited_served_window(self):
        self.reject_metric("case_71", lambda x: x["ad_variant_id"] == "ad_200",
                           lambda x: x["creative_clearance"].update(window_ms=[31700, 35800]),
                           "served window")

    def test_crops_and_gallery_formats(self):
        for key, ad in (("case_188", "ad_34"), ("case_303", "ad_33"), ("case_638", "ad_71")):
            p = self.plan(key)
            self.assertEqual(p.trace["bookings"][0]["ad_id"], ad)
        approved = self.plan("case_638")
        self.assertIn("top 76%", approved.row["rationale"])
        self.assertEqual(self.plan("case_639").row["allocations_json"], "[]")

    def test_pool_sums_and_denominators(self):
        p = self.plan("case_107")
        pool = p.trace["arm_reconciliation"]["delivery_574"]
        self.assertEqual(pool.delivery_ids, ("delivery_574", "delivery_575"))
        self.assertEqual((pool.spend_usd, pool.qualifying_outcomes, pool.numerator, pool.denominator),
                         (Decimal("582.48"), 168, 80, 936))
        self.assertEqual(p.trace["bookings"][0]["ad_id"], "ad_156")
        self.assertEqual(self.plan("case_161").trace["bookings"][0]["ad_id"], "ad_92")

    def test_pending_and_overlapping_batches_keep_separate_evidence(self):
        self.assertEqual(self.plan("case_58").trace["bookings"][0]["ad_id"], "ad_131")
        p = self.plan("case_52")
        self.assertEqual(p.trace["arm_reconciliation"]["delivery_622"].delivery_ids, ("delivery_623",))
        self.assertEqual(p.trace["arm_reconciliation"]["delivery_622"].status, "separate")
        self.assertEqual(self.plan("case_638").trace["arm_reconciliation"]["delivery_2469"].status, "unverified")

    def test_evaluator_rejects_pooling_without_proof(self):
        pooled = next(x["pooled_decision"] for x in json.loads(self.plan("case_107").row["decision_metrics_json"])
                      if "pooled_decision" in x)
        self.reject_metric("case_638", lambda x: x["delivery_ids"] == ["delivery_2469"],
                           lambda x: x.update(pooled_decision=pooled), "unsupported pooling")
        self.reject_metric("case_107", lambda x: "pooled_decision" in x,
                           lambda x: x["pooled_decision"]["secondary"].update(numerator=81), "pooled numerator")

    def test_bound_preserves_pending_and_handles_inclusive_ceiling(self):
        for key, delivery, ad, best, worst in (
            ("case_642", "delivery_2483", "ad_191", 0, 2), ("case_643", "delivery_2486", "ad_107", 1, 3)
        ):
            p = self.plan(key)
            record = next(x for x in json.loads(p.row["decision_metrics_json"]) if x["delivery_ids"] == [delivery])
            self.assertEqual((record["secondary_bounds"]["best_rate_pct"], record["secondary_bounds"]["worst_rate_pct"]),
                             (best, worst))
            self.assertEqual(record["secondary"]["status"], "pending")
            self.assertIsNone(record["secondary"]["value"])
            self.assertIsNone(record["secondary"]["meets_limit"])
            self.assertEqual(p.trace["bookings"][0]["ad_id"], ad)

    def test_evaluator_rejects_funding_on_failed_worst_case(self):
        p = self.plan("case_643")
        allocations = json.loads(p.row["allocations_json"])
        allocations[0]["ad_variant_id"] = "ad_191"
        row = {**p.row, "allocations_json": json.dumps(allocations)}
        self.assertIn("expected eligible confirmed placement", validate_row(self.engine, "case_643", row)[0])
        self.reject_metric("case_643", lambda x: "secondary_bounds" in x,
                           lambda x: x["secondary_bounds"].update(worst_rate_pct=2), "worst-case rate")

    def test_ordinary_pending_has_no_imputed_worst_case(self):
        e = self.engine.get_case_evidence("case_85")
        self.assertEqual(bounded_audits(e), {})
        p = self.plan("case_85")
        self.assertIn("secondary-report_749", p.row["rationale"])
        self.assertIn("2026-10-22", p.row["rationale"])
        e = self.engine.get_case_evidence("case_642")
        q = e.request.question.replace("the denominator stays 100", "the denominator stays 101")
        self.assertEqual(bounded_audits(replace(e, request=replace(e.request, question=q))), {})
