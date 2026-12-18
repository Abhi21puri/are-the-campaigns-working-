"""Signed prices, fixed populations, dates, and mutation checks."""

from dataclasses import replace
from datetime import date
from decimal import Decimal
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from campaign import EvidenceEngine, plan_case
from campaign.experiment_feasibility import assess_experiment, read_experiment
from evaluation.validation import validate_row


class ExperimentFeasibilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = EvidenceEngine()

    def proposal(self, case_id):
        plan = plan_case(case_id, self.engine)
        self.assertEqual(plan.trace["validation"]["errors"], [])
        test, = [x for x in json.loads(plan.row["comparisons_json"]) if x["status"] == "proposed"]
        self.assertEqual(test["available_for_test_usd"], float(plan.row["unallocated_budget_usd"]))
        return plan, test

    def test_sample_per_arm_budgets_without_spending_test_reserves(self):
        for key, balance, expected in [("case_636", 60, True), ("case_637", 30, False)]:
            _, t = self.proposal(key)
            self.assertEqual(t["available_for_test_usd"], balance)
            self.assertEqual(t["estimated_cost_usd"], 50)
            self.assertIs(t["fits_budget"], expected)
            self.assertNotIn("fits_deadline", t)

    def test_ikea_fee_once_and_test_deadline_distinct_from_rollout(self):
        plan, t = self.proposal("case_50")
        quote = t["experiment_options"][0]
        self.assertEqual(plan.trace["request"].decision_deadline, date(2026, 1, 30))
        self.assertEqual((quote["quoted_media_usd"], quote["one_time_fee_usd"], quote["estimated_cost_usd"]),
                         (22, 6, 50))
        self.assertEqual((quote["delivery_days"], quote["review_days"], quote["result_date_if_enrolled"]),
                         (1, 2, "2026-01-31"))
        self.assertIs(t["fits_deadline"], True)
        _, t = self.proposal("case_88")
        self.assertIs(t["fits_deadline"], True)
        self.assertIs(t["fits_budget"], False)

    def test_cadbury_equality_and_later_talent_clearance(self):
        _, first = self.proposal("case_138")
        _, late = self.proposal("case_426")
        self.assertEqual((first["estimated_cost_usd"], late["estimated_cost_usd"]), (46, 46))
        self.assertEqual(first["experiment_options"][0]["eligible_per_arm"], 24)
        self.assertEqual((first["experiment_options"][0]["result_date_if_enrolled"],
                          late["experiment_options"][0]["result_date_if_enrolled"]),
                         ("2026-12-13", "2026-12-14"))
        self.assertIs(first["fits_deadline"], True)
        self.assertIs(late["fits_deadline"], False)

    def test_postman_cutoff_total_price_throughput_and_lag(self):
        plan, t = self.proposal("case_433")
        incumbent, expedited = t["experiment_options"]
        self.assertEqual(t["selected_slot"], "Accelerated")
        self.assertEqual(t["estimated_cost_usd"], 22)
        self.assertEqual((expedited["source_id"], expedited["price_basis"], expedited["eligible_per_arm"]),
                         ("ad-limit_698", "whole_experiment", 17))
        self.assertEqual((incumbent["minimum_per_arm"], incumbent["daily_per_arm"],
                          incumbent["delivery_days"], incumbent["review_days"],
                          incumbent["result_date_if_enrolled"]), (24, 12, 2, 2, "2026-02-26"))
        self.assertEqual((expedited["minimum_per_arm"], expedited["daily_per_arm"],
                          expedited["delivery_days"], expedited["review_days"],
                          expedited["result_date_if_enrolled"]), (16, 16, 1, 2, "2026-02-25"))
        excluded = {s.source_id: s.reason for s in plan.trace["excluded_sources"]}
        self.assertEqual((excluded["ad-limit_697"], excluded["ad-limit_699"]), ("superseded", "future_publication"))

    def test_postman_each_option_fails_a_different_gate(self):
        _, t = self.proposal("case_459")
        incumbent, expedited = t["experiment_options"]
        self.assertIsNone(t["selected_slot"])
        self.assertEqual(t["feasibility_status"], "infeasible")
        self.assertEqual(incumbent["blocking_constraints"], ["result deadline"])
        self.assertEqual(expedited["blocking_constraints"], ["approved unique audience"])
        self.assertEqual(expedited["eligible_per_arm"], 13)
        self.assertIn("3 more distinct", expedited["remedies"][0])

    def test_choose_larger_sample_if_both_fit(self):
        e = self.engine.get_case_evidence("case_433")
        terms = read_experiment(e, "ad_24", "scope_253")
        assert terms is not None
        wider = replace(terms, deadline=date(2026, 2, 26))
        selected = assess_experiment(wider, Decimal(30), e.request.as_of)
        self.assertEqual(selected["selected_slot"], "Standard")
        self.assertEqual(selected["estimated_cost_usd"], 28)

    def test_missing_signed_terms_stay_unresolved(self):
        e = self.engine.get_case_evidence("case_433")
        e = replace(e, placements=tuple(replace(p, limit=None) for p in e.placements))
        terms = read_experiment(e, "ad_24", "scope_253", requested=True)
        outcome = assess_experiment(terms, Decimal(30), e.request.as_of)
        self.assertEqual(outcome["feasibility_status"], "unresolved")
        self.assertIsNone(outcome["fits_deadline"])
        self.assertIsNone(outcome["estimated_cost_usd"])
        self.assertIn("approved unique audience per arm", outcome["experiment_options"][0]["missing_terms"])

    def test_evaluator_detects_fee_and_signed_timing_errors(self):
        for key, field, wrong in [("case_50", "estimated_cost_usd", 56),
                                  ("case_433", "result_date_if_enrolled", "2026-02-24"),
                                  ("case_433", "source_id", "ad-limit_699"),
                                  ("case_459", "eligible_per_arm", 21)]:
            plan, t = self.proposal(key)
            t["experiment_options"][-1][field] = wrong
            comparisons = json.loads(plan.row["comparisons_json"])
            comparisons = [t if x["status"] == "proposed" else x for x in comparisons]
            altered = {**plan.row, "comparisons_json": json.dumps(comparisons)}
            self.assertIn(field, validate_row(self.engine, key, altered)[0])
