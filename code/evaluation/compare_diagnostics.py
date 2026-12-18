"""Report each allocation change between the preserved Phase 07 run and Phase 08."""

import csv
import json
from pathlib import Path
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from campaign.scored_diagnostics import write_json
from evaluation.diagnostic_replay import decode, read_json

ROOT = Path(__file__).resolve().parents[2] / "diagnostics"


def rows_in(directory):
    with (directory / "recommendations.csv").open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    lookup = {r["case_id"]: r for r in rows}
    if len(rows) != len(lookup):
        raise ValueError(f"Duplicate IDs in {directory.name}")
    return lookup


def amounts(row):
    return {(x["ad_variant_id"], x["scope"]["scope_id"]): x["allocation_usd"]
            for x in decode(row["allocations_json"])}


def compare_baseline(baseline=ROOT / "phase07", current=ROOT / "phase08"):
    before, after = rows_in(baseline), rows_in(current)
    if before.keys() != after.keys():
        raise ValueError("Both scored runs must cover the same requests before comparing allocations.")
    findings = read_json(current / "case_findings.json")
    gap_report = read_json(current / "summary.json")
    baseline_report = read_json(baseline / "summary.json")
    changes = {}
    for key, old in before.items():
        new = after[key]
        if amounts(old) == amounts(new) and old["unallocated_budget_usd"] == new["unallocated_budget_usd"]:
            continue
        active = findings[key]
        old_trace = read_json(baseline / "traces" / f"{key}.json")
        sources = set()
        reason_types = []
        for decision in active["clearance"].values():
            sources.update((decision["approval_id"], *decision["segment_ids"]))
        if active["clearance"]:
            reason_types.append("Applied the active creative conditions to the inspected assets and served windows.")
        for pool in active["pool_checks"].values():
            sources.update((*pool["delivery_ids"], *pool["outcome_ids"], *pool["review_ids"]))
            if pool["comparison_id"]:
                sources.add(pool["comparison_id"])
        if active["pool_checks"]:
            reason_types.append("Used supported pooled totals or separately eligible evidence for the booking.")
        for bound in active["bounded_audits"].values():
            sources.update(bound["source_ids"])
        if active["bounded_audits"]:
            reason_types.append("Applied the documented authorization bound while preserving the pending report.")
        changed_options = amounts(old).keys() | amounts(new).keys()
        for metric in decode(new["decision_metrics_json"]):
            if (metric["ad_variant_id"], metric["scope"]["scope_id"]) in changed_options:
                sources.update(metric["delivery_ids"])
                sources.update((*metric["primary"]["source_ids"], *metric["secondary"]["source_ids"]))
        changes[key] = dict(objective=active["objective"], before=decode(old["allocations_json"]),
                            after=decode(new["allocations_json"]), before_unallocated=old["unallocated_budget_usd"],
                            after_unallocated=new["unallocated_budget_usd"], previous_requirements=old_trace["unfinished"],
                            reasons=reason_types, sources=sorted(sources), rationale=new["rationale"])
    return {
        "scored_requests": len(before), "changed_allocations": len(changes),
        "unchanged_allocations": len(before) - len(changes),
        "decision_totals": {k: {"phase07": baseline_report[k], "phase08": gap_report[k]}
                            for k in ("funded", "supported_holds", "unresolved_holds", "execution_errors")},
        "changes": changes,
    }


if __name__ == "__main__":
    result = compare_baseline()
    write_json(ROOT / "phase08" / "allocation_changes.json", result)
    print(json.dumps({k: v for k, v in result.items() if k != "changes"}, indent=2))
