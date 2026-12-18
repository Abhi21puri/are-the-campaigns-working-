"""Regression checks for the final review of scored question handling."""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from campaign.api import EvidenceEngine
from campaign.diagnostic_findings import cohort_findings
from campaign.planner import plan_case
from evaluation.validation import validate_row


class QualityPassTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = EvidenceEngine()

    def test_benchmark_rejects_incomplete_session_counts(self):
        plan = plan_case("case_99", self.engine)
        text = plan.row["rationale"]
        for detail in ("delivery_2004", "322 landing engaged session", "9,492 landing page session", "final day is incomplete"):
            self.assertIn(detail, text)
        self.assertTrue(plan.trace["question_findings"]["benchmark_question"]["resolved"])
        self.assertNotIn("full scored request interpretation", text)

    def test_matched_outbound_benchmark_is_limited_to_engagement(self):
        plan = plan_case("case_601", self.engine)
        note = plan.trace["question_findings"]["benchmark_question"]["note"]
        for detail in ("delivery_2348", "1,134 outbound click", "32,242 impressions", "3.52%",
                       "directional outbound-click", "qualifying and secondary results for rollout"):
            self.assertIn(detail, note)
        self.assertEqual(validate_row(self.engine, "case_601", plan.row), [])
        unrelated = plan.trace["question_sources"].keys() - {"delivery_2348", "delivery_2345"}
        self.assertTrue(any(ref.startswith("outcome-report_") for ref in unrelated))
        altered = dict(plan.row)
        refs = json.loads(altered["evidence_refs_json"])
        refs.append({"source_id": "outcome-report_4154", "detail": "Peer report from another scored request."})
        altered["evidence_refs_json"] = json.dumps(refs, separators=(",", ":"))
        self.assertTrue(validate_row(self.engine, "case_601", altered))

    def test_funnel_distinguishes_unavailable_checkout_stage(self):
        plan = plan_case("case_202", self.engine)
        note = plan.trace["question_findings"]["funnel_or_comparison_question"]
        self.assertIn("gross export counts units", note["note"])
        self.assertIn("no confirmed report for checkout starts", note["note"])
        self.assertFalse(note["resolved"])
        self.assertIn("funnel_or_comparison_question", cohort_findings(self.engine, self.engine.scored["case_202"], plan)["gaps"])

    def test_assigned_arm_excludes_repeat_shoppers_and_preserves_pending(self):
        nashik = plan_case("case_52", self.engine)
        comparison = nashik.trace["creative_analysis"]["completed"][0]
        treatment = next(arm for arm in comparison["arm_results"] if arm["arm_id"] == "arm_02")
        self.assertEqual(treatment["included_delivery_ids"], ["delivery_622"])
        self.assertIn("repeat shoppers", comparison["finding"])
        sandbox = plan_case("case_58", self.engine)
        comparison = sandbox.trace["creative_analysis"]["completed"][0]
        self.assertIn("25 browser-session dashboard rows", comparison["finding"])
        self.assertIn("85 browser-session dashboard rows", comparison["finding"])
        self.assertIn("outcome-report_5213", sandbox.row["rationale"])
        self.assertEqual(cohort_findings(self.engine, self.engine.scored["case_58"], sandbox)["gaps"],
                         ["assignment_reconciliation", "pending_or_missing_eligible_evidence"])

    def test_draft_tests_answer_the_second_question_without_changing_rollout(self):
        visual = plan_case("case_320", self.engine).trace["creative_analysis"]["proposed"][0]
        self.assertEqual(visual["varied"], ["opening shot"])
        self.assertIn("sit on the ear in the same activity", visual["treatment"])
        shared = plan_case("case_264", self.engine).trace["creative_analysis"]["proposed"][0]
        self.assertEqual(shared["ad_variant_id"], "ad_25")
        self.assertIn("finance team", shared["treatment"])
        approved = plan_case("case_61", self.engine)
        test = approved.trace["creative_analysis"]["proposed"][0]
        self.assertIn("explore the first session", test["treatment"])
        self.assertIn("edited version cleared separately", test["treatment"])
        self.assertEqual(test["authorization"], "design only")
