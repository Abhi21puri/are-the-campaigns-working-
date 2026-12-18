"""Delivery, creative evidence and independent replay regressions."""

import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from campaign import EvidenceEngine, plan_case
from evaluation.validation import validate_row


class CreativeAnalysisTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = EvidenceEngine()

    def plan(self, key):
        p = plan_case(key, self.engine)
        self.assertEqual(p.trace["validation"]["errors"], [])
        return p

    def test_chagee_full_image_difference(self):
        p = self.plan("case_32")
        analyzed, proposal = json.loads(p.row["comparisons_json"])
        self.assertEqual(analyzed["comparison_id"], "ab-test_32")
        self.assertEqual(analyzed["arms"], ["arm_01", "arm_02"])
        self.assertEqual(set(analyzed["varied"]), {"cup composition", "featured flavor"})
        self.assertIn("6 more qualifying outcomes at equal spend", analyzed["finding"])
        self.assertIn("holding flavor fixed", analyzed["finding"])
        self.assertEqual([arm["summary"]["qualifying_outcomes"] for arm in analyzed["arm_results"]], [18, 12])
        self.assertEqual(proposal["varied"], ["cup count"])
        self.assertIn("one oolong cup versus two oolong cups", proposal["treatment"])
        self.assertIn("same oolong flavor", proposal["treatment"])
        self.assertIn("framing", proposal["treatment"])

    def test_starbucks_segment_test_is_separate_from_rollout(self):
        p = self.plan("case_34")
        self.assertEqual(p.row["allocations_json"], "[]")
        rec, = json.loads(p.row["creative_recommendations_json"])
        self.assertIn("6.233", rec["reference"])
        self.assertIn("settled fulfilled orders and uninstalls", rec["reference"])
        data = {r["source_id"]: r for r in rec["segment_evidence"]}
        self.assertAlmostEqual(data["video-segment_443"]["clicks_per_100"], 700/980)
        self.assertAlmostEqual(data["video-segment_473"]["clicks_per_100"], 2900/549)
        proposal, = json.loads(p.row["comparisons_json"])
        self.assertEqual(proposal["varied"], ["opening shot"])
        self.assertEqual(proposal["authorization"], "future placement approval required")

    def test_jbl_completed_results_keep_served_cuts_distinct(self):
        p = self.plan("case_71")
        tested = p.trace["creative_analysis"]["completed"][0]
        self.assertEqual(tested["varied"], ["served video window"])
        self.assertEqual([a["delivery_results"][0]["window_ms"] for a in tested["arm_results"]],
                         [[400, 4400], [31700, 35800]])
        self.assertIn("ad_200 in scope_1094 at USD 150", tested["finding"])
        rec = p.trace["creative_analysis"]["recommendations"][0]
        self.assertEqual(rec["ad_variant_id"], "ad_200")
        self.assertIn("ad-limit_819", rec["source_ids"])

    def test_samsung_pooled_result_and_fold8_copy(self):
        p = self.plan("case_107")
        results = json.loads(p.row["comparisons_json"])[0]["arm_results"]
        self.assertEqual(results[0]["included_delivery_ids"], ["delivery_573"])
        self.assertEqual(results[1]["included_delivery_ids"], ["delivery_574", "delivery_575"])
        self.assertEqual(results[1]["summary"]["qualifying_outcomes"], 168)
        self.assertEqual(results[1]["summary"]["secondary"]["denominator"], 936)

    def test_open_countertop_list_is_excluded(self):
        p = self.plan("case_52")
        analyzed = p.trace["creative_analysis"]["completed"][0]
        treatment = analyzed["arm_results"][1]
        self.assertEqual(treatment["basis"], "placement_only")
        self.assertEqual(treatment["included_delivery_ids"], ["delivery_622"])
        self.assertIn("delivery_623", treatment["delivery_ids"])
        self.assertEqual(treatment["excluded_from_summary"][0]["delivery_id"], "delivery_623")
        self.assertEqual(treatment["summary"]["qualifying_outcomes"], 24)

    def test_pending_remains_unsettled_and_zero_gate_is_separate(self):
        p = self.plan("case_85")
        treatment = p.trace["creative_analysis"]["completed"][0]["arm_results"][1]
        self.assertEqual(treatment["summary"]["secondary"]["status"], "pending")
        self.assertIsNone(treatment["summary"]["secondary"]["value"])
        self.assertEqual(self.plan("case_83").trace["creative_analysis"]["proposed"], [])
        self.assertTrue(self.plan("case_55").trace["creative_analysis"]["proposed"])

    def test_engagement_peer_is_not_used_for_rollout(self):
        p = self.plan("case_33")
        rec = next(x for x in p.trace["creative_analysis"]["recommendations"] if "peer-inspired" in x["element"])
        self.assertIn("Free Delivery", rec["reference"])
        self.assertIn("Cash-on-delivery", rec["reference"])
        self.assertIn("ad_91", rec["source_ids"])
        self.assertIn("delivery_736", rec["source_ids"])
        self.assertNotIn("ad_91", p.row["allocations_json"])

    def test_language_and_actual_cta_changes(self):
        for key, expected in (("case_640", ["ad copy"]), ("case_641", ["ad copy", "CTA label"])):
            analyzed = self.plan(key).trace["creative_analysis"]["completed"][0]
            self.assertEqual(analyzed["varied"], expected)
            self.assertEqual({r["copy_languages"][0] for r in analyzed["arm_results"]}, {"English", "Telugu"})
            self.assertTrue(all(r["audience_languages"] for r in analyzed["arm_results"]))

    def test_dresser_model_check_does_not_use_phone_trade_in_copy(self):
        proposal, = self.plan("case_50").trace["creative_analysis"]["proposed"]
        self.assertIn("dresser model", proposal["treatment"])
        self.assertNotIn("phone", proposal["treatment"])

    def test_estimated_two_arm_media_and_signed_timeline(self):
        for key, fits in (("case_636", True), ("case_637", False)):
            proposal, = self.plan(key).trace["creative_analysis"]["proposed"]
            self.assertEqual(proposal["estimated_cost_usd"], 50)
            self.assertEqual(proposal["fits_budget"], fits)
        proposal, = self.plan("case_426").trace["creative_analysis"]["proposed"]
        self.assertEqual(proposal["feasibility_status"], "infeasible")
        self.assertIs(proposal["fits_budget"], True)
        self.assertIs(proposal["fits_deadline"], False)

    def test_evaluator_rejects_wrong_arm_totals_factors_and_segment(self):
        def invalidate(key, column, mutate, text):
            p = self.plan(key)
            content = json.loads(p.row[column])
            mutate(content)
            row = {**p.row, column: json.dumps(content)}
            self.assertIn(text, validate_row(self.engine, key, row)[0])

        invalidate("case_107", "comparisons_json",
                   lambda rows: rows[0]["arm_results"][1]["summary"].update(qualifying_outcomes=169),
                   "incorrect aggregate result")
        invalidate("case_32", "comparisons_json", lambda rows: rows[0]["varied"].remove("featured flavor"),
                   "changed elements")
        invalidate("case_34", "creative_recommendations_json",
                   lambda rows: rows[0]["segment_evidence"][0].update(initial_playbacks=981),
                   "engagement counts")

    def test_evaluator_rejects_unpublished_or_missing_completed_result(self):
        p = self.plan("case_32")
        items = json.loads(p.row["comparisons_json"])
        mutated = [item for item in items if item["status"] == "proposed"]
        row = {**p.row, "comparisons_json": json.dumps(mutated)}
        self.assertIn("missing completed comparison", validate_row(self.engine, "case_32", row)[0])
        items[0]["comparison_id"] = "ab-test_9999"
        row["comparisons_json"] = json.dumps(items)
        self.assertIn("not visible at cutoff", validate_row(self.engine, "case_32", row)[0])
