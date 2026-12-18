"""Inspect evidence, plan one case or run diagnostics."""

import argparse
import json
from pathlib import Path
import sys

from campaign import Config, EvidenceEngine, EvidenceError, plan_case
from campaign.diagnostics import run_samples
from campaign.final_run import generate_final
from campaign.scored_diagnostics import run_scored


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--case", help="Inspect cutoff-safe evidence")
    mode.add_argument("--plan", help="Inspect one recommendation and its support status")
    mode.add_argument("--samples", nargs="+", help="Write sample recommendations and traces")
    mode.add_argument("--all-samples", action="store_true")
    mode.add_argument("--final-scored", action="store_true", help="Generate root output.csv, scored traces and a run manifest")
    mode.add_argument("--diagnose-scored", action="store_true", help="Run scored cases under diagnostics/phase08")
    parser.add_argument("--dataset", type=Path, help="Optional path to the release directory")
    args = parser.parse_args()
    try:
        engine = EvidenceEngine(Config(args.dataset) if args.dataset else None)
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8")
        if args.case:
            print(engine.get_case_evidence(args.case).to_json(indent=2))
        elif args.plan:
            plan = plan_case(args.plan, engine)
            summary = {k: json.loads(v) if k.endswith("_json") else v for k, v in plan.row.items()}
            print(json.dumps({"support": plan.trace["support"], "unfinished": plan.trace["unfinished"],
                              "validation": plan.trace["validation"], "recommendation": summary},
                             ensure_ascii=False, indent=2))
            return int(not plan.trace["validation"]["passed"])
        elif args.final_scored:
            print(json.dumps(generate_final(engine), indent=2))
        elif args.diagnose_scored:
            summary = run_scored(engine)
            print(json.dumps({k: v for k, v in summary.items() if k != "gap_categories"}, indent=2))
            return int(bool(summary["execution_errors"] or summary["planner_validation_failed"]))
        else:
            summary = run_samples(engine, args.samples or list(engine.samples))
            print(json.dumps(summary, indent=2))
            return int(bool(summary["technical_errors"]))
    except (EvidenceError, OSError, ValueError) as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
