"""Publish an intact scored run from the same planner used by diagnostics."""

from datetime import datetime, timezone
from hashlib import file_digest, sha256
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from .api import EvidenceEngine
from .config import EvidenceError
from .scored_diagnostics import run_scored, write_json

ROOT = Path(__file__).resolve().parents[2]
TRACES = Path("code/scored_traces")
EVALUATION = Path("code/evaluation")
MANIFEST = EVALUATION / "run_manifest.json"
CSV = Path("output.csv")
OBSERVATIONS = Path("code/campaign/media_observations.json")


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest().upper()


def input_fingerprint(dataset: Path) -> dict:
    entries = sorted((p for p in dataset.rglob("*") if p.is_file()),
                     key=lambda p: p.relative_to(dataset).as_posix().casefold())
    casefold_names = [p.relative_to(dataset).as_posix().casefold() for p in entries]
    hashes = [digest(p) for p in entries]
    return {"file_count": len(entries),
            "sha256": sha256("\n".join(hashes).encode("utf-8")).hexdigest().upper(),
            "paths_sha256": sha256("\n".join(casefold_names).encode("utf-8")).hexdigest().upper()}


def generate_final(engine: EvidenceEngine, root: Path = ROOT) -> dict:
    """Produce the CSV and traces together. The manifest is published last."""
    if len(engine.scored) != 500:
        raise EvidenceError("The final scored release must contain exactly 500 requests")
    accounting = tuple(engine.scored)
    started_at = datetime.now(timezone.utc)
    start = perf_counter()
    run_id = started_at.strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:10]
    stage = root / "diagnostics" / "final" / run_id
    dataset_before = input_fingerprint(engine.config.dataset)
    observations_digest = digest(root / OBSERVATIONS)
    summary = run_scored(engine, stage, run_id=run_id)
    if summary["generated"] != len(accounting) or summary["execution_errors"] or summary["planner_validation_failed"]:
        raise EvidenceError(f"Final generation did not pass its per-case checks. Inspect {stage}")
    if input_fingerprint(engine.config.dataset) != dataset_before or digest(root / OBSERVATIONS) != observations_digest:
        raise EvidenceError("The dataset or reviewed observations changed while generating plans")

    traces = root / TRACES
    traces.mkdir(parents=True, exist_ok=True)
    stray = {p.name for p in traces.glob("*.json")} - {f"{key}.json" for key in accounting}
    if stray:
        raise EvidenceError(f"Unexpected existing trace files in {traces}: {sorted(stray)}")
    source_traces = stage / "traces"
    entries = {key: digest(source_traces / f"{key}.json") for key in accounting}
    generated = stage / "recommendations.csv"
    output_digest = digest(generated)
    generated.replace(root / CSV)
    for key in accounting:
        filename = f"{key}.json"
        (source_traces / filename).replace(traces / filename)
    manifest = {
        "run_id": run_id, "started_utc": started_at.isoformat(),
        "finished_utc": datetime.now(timezone.utc).isoformat(),
        "generation_wall_seconds": round(perf_counter() - start, 6),
        "case_count": len(accounting), "case_ids": list(accounting),
        "dataset": dataset_before, "media_observations_sha256": observations_digest,
        "output_sha256": output_digest, "trace_sha256": entries,
        "runtime_usage": summary["runtime_usage"],
    }
    write_json(root / MANIFEST, manifest)
    return {k: v for k, v in manifest.items() if k not in ("case_ids", "trace_sha256")}
