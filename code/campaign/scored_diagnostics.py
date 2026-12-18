"""Run all scored requests through the public planner and account for every ID."""

from collections import Counter
import json
from pathlib import Path
import re
from time import perf_counter

from .api import EvidenceEngine
from .diagnostic_findings import cohort_findings, summarize_findings
from .output import HEADER, encode, write_samples
from .planner import plan_case

DIRECTORY = Path(__file__).resolve().parents[2] / "diagnostics" / "phase08"


def write_json(path: Path, data: dict, *, compact: bool = False) -> None:
    payload = encode(data) if compact else json.dumps(json.loads(encode(data)), indent=2, ensure_ascii=False)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(payload + "\n", encoding="utf-8", newline="\n")
    temporary.replace(path)


def run_scored(engine: EvidenceEngine, directory: Path = DIRECTORY, *, run_id: str | None = None) -> dict:
    """Keep returned plans even if they fail validation. Exceptions get a different verdict."""
    start = perf_counter()
    traces = directory / "traces"
    traces.mkdir(parents=True, exist_ok=True)
    rows, failures, findings = [], {}, {}
    checks: dict[str, list[str]] = {}
    usage = Counter(calls=0, input_tokens=0, output_tokens=0, estimated_cost_usd=0)
    providers: set[str] = set()
    models: set[str] = set()
    for key, request in engine.scored.items():
        if not re.fullmatch(r"case_\d+", key):
            raise ValueError(f"Unsafe scored case ID {key!r}")
        trace_path = traces / f"{key}.json"
        stage = "planner"
        try:
            plan = plan_case(key, engine)
            stage = "diagnostic serialization"
            if tuple(plan.row) != HEADER or not all(isinstance(value, str) for value in plan.row.values()):
                raise ValueError("Planner returned a row that cannot be serialized on the diagnostic CSV")
            case_findings = cohort_findings(engine, request, plan)
            encode(case_findings)
            if run_id is not None:
                plan.trace["scored_run_id"] = run_id
                plan.trace["review_flags"] = case_findings["gaps"]
            write_json(trace_path, plan.trace, compact=True)
        except Exception as exc:
            failures[key] = {"objective": request.objective, "stage": stage,
                             "type": type(exc).__name__, "message": str(exc)}
            trace_path.unlink(missing_ok=True)
            continue
        rows.append(plan.row)
        if not plan.trace["validation"]["passed"]:
            checks[key] = plan.trace["validation"]["errors"]
        reported_usage = plan.trace["runtime_usage"]
        providers.update(reported_usage["providers"])
        models.update(reported_usage.get("models", []))
        usage.update({field: value for field, value in reported_usage.items() if field not in ("providers", "models")})
        findings[key] = case_findings

    if len(rows) + len(failures) != len(engine.scored) or set(findings) & set(failures):
        raise RuntimeError("Scored accounting did not reconcile")
    temporary_dir = directory / "serialized"
    temporary_dir.mkdir(exist_ok=True)
    temporary_csv = temporary_dir / "recommendations.csv"
    write_samples(temporary_csv, rows)
    temporary_csv.replace(directory / "recommendations.csv")
    temporary_dir.rmdir()
    write_json(directory / "failures.json", failures)
    write_json(directory / "case_findings.json", findings)
    write_json(directory / "experiment_feasibility.json", {
        key: {"request": engine.scored[key].question,
              "rollout_remainder_usd": case["unallocated_budget_usd"],
              **(case["creative_coverage"]["experiment"] or {"feasibility_status": "unresolved"})}
        for key, case in findings.items() if case["creative_coverage"]["phase08"]
    })
    summary = summarize_findings(engine, findings, failures, checks)
    summary["runtime_usage"] = {**dict(usage), "providers": sorted(providers), "models": sorted(models)}
    summary["elapsed_seconds"] = round(perf_counter() - start, 6)
    write_json(directory / "summary.json", summary)
    return summary
