"""Optional post-run regression comparison. Never imported by the agent."""

from collections import Counter
import csv
from decimal import Decimal
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _read(path: Path) -> dict:
    with path.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    indexed = {row["case_id"]: row for row in rows}
    if len(indexed) != len(rows):
        raise ValueError(f"Duplicate ID in {path.name}")
    return indexed


def _entries(row, field):
    return {(obj["ad_variant_id"], obj["scope"]["scope_id"]): obj
            for obj in json.loads(row[field], parse_float=Decimal)}


def _spending(row):
    return ({key: a["allocation_usd"] for key, a in _entries(row, "allocations_json").items()},
            Decimal(row["unallocated_budget_usd"]))


def compare() -> dict:
    generated = _read(ROOT / "diagnostics/final/samples/recommendations.csv")
    expected = _read(ROOT / "dataset/sample_output.csv")
    if generated.keys() != expected.keys():
        raise ValueError("Generate all samples and validate coverage before comparing")
    differences, errors = [], []
    checked = 0
    objectives, evidence, unfinished = {}, Counter(), {}

    for key, reference in expected.items():
        actual = generated[key]
        first_metric = next(iter(_entries(reference, "decision_metrics_json").values()))
        objective = first_metric["primary"]["name"]
        counts = objectives.setdefault(objective, {"checked": 0, "matched": 0})
        counts["checked"] += 1
        if _spending(actual) == _spending(reference):
            counts["matched"] += 1
        else:
            differences.append(key)
        a_refs, r_refs = ({x["source_id"] for x in json.loads(row["evidence_refs_json"])}
                          for row in (actual, reference))
        evidence.update(worked=len(r_refs), generated=len(a_refs), shared=len(a_refs & r_refs))
        if r_refs - a_refs:
            evidence["cases_with_missing_worked_ids"] += 1
        for section in ("creative_recommendations_json", "comparisons_json"):
            if len(json.loads(actual[section])) < len(json.loads(reference[section])):
                unfinished.setdefault(section, []).append(key)
        measured = _entries(actual, "decision_metrics_json")
        for pair, metrics in _entries(reference, "decision_metrics_json").items():
            checked += 1
            for field in ("primary", "secondary"):
                source = metrics[field]
                observed = measured.get(pair, {}).get(field, {})
                match = all(source.get(k) == observed.get(k) for k in
                            ("name", "unit", "status", "operator", "limit", "meets_limit"))
                x, y = source["value"], observed.get("value")
                if not match or (x is None) != (y is None) or (
                        x is not None and abs(x - y) > Decimal("0.005")):
                    errors.append([key, pair, field])
    return {"allocation_matches": len(expected) - len(differences),
            "allocation_differences": differences, "metric_pairs_checked": checked,
            "metric_fields_checked": 2 * checked, "metric_discrepancies": errors,
            "by_objective": objectives, "evidence_id_counts_by_case": dict(evidence),
            "sections_with_fewer_entries_than_worked": unfinished}


if __name__ == "__main__":
    print(json.dumps(compare(), indent=2))
