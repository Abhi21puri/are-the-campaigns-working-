"""Sample runs are kept outside both submission files and scored traces."""

from collections import Counter
import json
from pathlib import Path
import re
from time import perf_counter

from .api import EvidenceEngine
from .config import EvidenceError
from .output import encode, write_samples
from .planner import plan_case

DIRECTORY = Path(__file__).resolve().parents[2] / "diagnostics" / "final" / "samples"


def run_samples(engine: EvidenceEngine, keys: list[str]) -> dict:
    if len(set(keys)) != len(keys) or any(k not in engine.samples or not re.fullmatch(r"case_\d+", k)
                                         for k in keys):
        raise EvidenceError("Use unique sample IDs only for diagnostic files")
    start = perf_counter()
    traces = DIRECTORY / "sample_traces"
    traces.mkdir(parents=True, exist_ok=True)
    results, rows, failures = {}, [], {}
    for key in keys:
        try:
            result = plan_case(key, engine)
            trace = result.trace
            (traces / f"{key}.json").write_text(encode(trace) + "\n", encoding="utf-8", newline="\n")
            if not trace["validation"]["passed"]:
                failures[key] = trace["validation"]["errors"]
                continue
            rows.append(result.row)
            results[key] = {"support": trace["support"], "unfinished": trace["unfinished"],
                            "advanced": bool(trace["requirements"].advanced),
                            "creative": bool(trace["creative_analysis"]["recommendations"]),
                            "comparison": bool(trace["creative_analysis"]["completed"] or trace["creative_analysis"]["proposed"])}
        except Exception as exc:
            failures[key] = [f"{type(exc).__name__}: {exc}"]
    write_samples(DIRECTORY / "recommendations.csv", rows)
    support = Counter(v["support"] for v in results.values())
    summary = {"requested": len(keys), "validated": len(rows),
               "full": support["full"], "partial": support["partial"],
               **{name: sum(v[name] for v in results.values())
                  for name in ("advanced", "creative", "comparison")},
               "technical_errors": failures, "model_calls": 0,
               "input_tokens": 0, "output_tokens": 0, "runtime_ai_cost_usd": 0,
               "elapsed_seconds": round(perf_counter() - start, 6)}
    (DIRECTORY / "coverage.json").write_text(
        json.dumps({**summary, "cases": results}, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8", newline="\n")
    return summary
