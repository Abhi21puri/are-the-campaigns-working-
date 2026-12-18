"""Exercise scored accounting, evidence replay, and budget-hold explanations."""

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from campaign import EvidenceEngine, plan_case
from campaign.scored_diagnostics import run_scored
from evaluation.diagnostic_replay import decode, read_json, replay_diagnostics


class ScoredDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.engine = EvidenceEngine()
        cases = ("case_429", "case_470", "case_642")
        self.engine.scored = {key: self.engine.scored[key] for key in cases}
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name) / "phase05"

    def test_hold_groups_keep_source_citations(self):
        run_scored(self.engine, self.directory)
        findings = read_json(self.directory / "case_findings.json")
        self.assertEqual(findings["case_429"]["hold"]["status"], "supported")
        self.assertEqual(findings["case_470"]["hold"]["status"], "supported")
        self.assertIsNone(findings["case_642"]["hold"])
        self.assertTrue(findings["case_642"]["bounded_audits"]["delivery_2483"]["clears"])
        self.assertIn("secondary-report_2524", findings["case_429"]["hold"]["candidates"][0]["sources"])
        self.assertIn("ad-limit_740", findings["case_470"]["hold"]["candidates"][1]["sources"])

    def test_exception_recorded_once_and_later_case_runs(self):
        run_scored(self.engine, self.directory)

        def one_error(key, engine):
            if key == "case_470":
                raise RuntimeError("simulated planner failure")
            return plan_case(key, engine)

        with patch("campaign.scored_diagnostics.plan_case", side_effect=one_error):
            result = run_scored(self.engine, self.directory)
        self.assertEqual(result["generated"], 2)
        self.assertEqual(result["execution_errors"], 1)
        self.assertFalse((self.directory / "traces" / "case_470.json").exists())
        replay = replay_diagnostics(self.engine, self.directory)
        self.assertEqual((replay["passed"], replay["execution_errors"], replay["accounted"]), (2, 1, 3))
        self.assertEqual(replay["coverage_errors"], [])
        self.assertEqual(replay["cases"]["case_470"]["verdict"], "execution_error")
        self.assertEqual(replay["cases"]["case_470"]["errors"][0]["stage"], "planner")

    def test_trace_value_mutation_detected(self):
        run_scored(self.engine, self.directory)
        path = self.directory / "traces" / "case_470.json"
        altered = json.loads(path.read_text(encoding="utf-8"))
        altered["candidates"][0]["evidence"]["delivery"]["spend_usd"] = 0
        path.write_text(json.dumps(altered) + "\n", encoding="utf-8", newline="\n")
        replay = replay_diagnostics(self.engine, self.directory)
        verdict = replay["cases"]["case_470"]
        self.assertEqual(verdict["verdict"], "failed")
        self.assertTrue(verdict["row_passed"])
        self.assertFalse(verdict["trace_passed"])
        self.assertIn("changed a source observation", verdict["errors"][0])

    def test_trace_coverage_and_invalid_json(self):
        run_scored(self.engine, self.directory)
        (self.directory / "traces" / "case_429.json").unlink()
        verdict = replay_diagnostics(self.engine, self.directory)
        self.assertIn("Trace IDs must match generated CSV IDs exactly", verdict["coverage_errors"])
        self.assertEqual(verdict["cases"]["case_429"]["verdict"], "failed")
        for text in ('{"cap":5,"cap":6}', '{"budget":NaN}'):
            with self.assertRaises(ValueError):
                decode(text)

    def test_trace_running_shared_balance(self):
        engine = EvidenceEngine()
        key = "case_221"
        engine.scored = {key: engine.scored[key]}
        run_scored(engine, self.directory)
        self.assertEqual(replay_diagnostics(engine, self.directory)["passed"], 1)
        path = self.directory / "traces" / f"{key}.json"
        altered = json.loads(path.read_text(encoding="utf-8"))
        altered["bookings"][-1]["shared_room_usd"] = 15
        path.write_text(json.dumps(altered) + "\n", encoding="utf-8", newline="\n")
        result = replay_diagnostics(engine, self.directory)["cases"][key]
        self.assertTrue(result["row_passed"])
        self.assertIn("trace running balances differ", result["errors"][0])

    def test_supported_holds_explain_both_alternatives(self):
        audit = plan_case("case_429", self.engine)
        self.assertEqual(audit.row["allocations_json"], "[]")
        for fragment in ("93/100", "92/100", "live-mode misroutes"):
            self.assertIn(fragment, audit.row["rationale"])
        finance = plan_case("case_470", self.engine)
        self.assertEqual(finance.row["allocations_json"], "[]")
        for fragment in ("USD -44.00 net", "USD -35.25 net", "nonpositive"):
            self.assertIn(fragment, finance.row["rationale"])
