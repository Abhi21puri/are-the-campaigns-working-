"""Verify the exact written final run and produce its submission reports."""

from collections import Counter
import csv
from decimal import Decimal
from io import StringIO
from pathlib import Path
import re

from campaign.final_run import CSV, EVALUATION, MANIFEST, OBSERVATIONS, ROOT, TRACES, digest, input_fingerprint
from campaign.scored_diagnostics import write_json
from .diagnostic_replay import decode, read_json, replay_rows
from .final_reports import evaluation_md, usage_md, write_report
from .validation import FIELDS

_QUOTED = re.compile(r'"(?:[^"\\]|\\.)*"')


def read_final_csv(path: Path, template: Path, case_ids: tuple[str, ...]) -> dict:
    raw = path.read_bytes()
    if b"\r" in raw or raw.startswith(b"\xef\xbb\xbf") or not raw.endswith(b"\n"):
        raise ValueError("output.csv must use UTF-8 without BOM and LF endings")
    with template.open(encoding="utf-8-sig", newline="") as source:
        official = tuple(next(csv.reader(source, strict=True)))
    with StringIO(raw.decode("utf-8"), newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        if tuple(reader.fieldnames or ()) != official or official != FIELDS:
            raise ValueError("output.csv must match the published header and column order")
        rows = {}
        for row in reader:
            key = row.get("case_id")
            if key in rows or key not in case_ids or None in row or any(value is None for value in row.values()):
                raise ValueError(f"Duplicate, invalid or malformed CSV record for {key!r}")
            for field in (name for name in FIELDS if name.endswith("_json")):
                text = row[field]
                if re.search(r"\s", _QUOTED.sub("", text)):
                    raise ValueError(f"{key} {field} must use compact single-line JSON")
                value = decode(text)
                if not isinstance(value, list) or any(not isinstance(obj, dict) for obj in value):
                    raise ValueError(f"{key} {field} must contain an array of objects")
            rows[key] = row
    if tuple(rows) != case_ids:
        raise ValueError("output.csv must contain the scored IDs exactly once in input order")
    return rows


def _amounts(row: dict) -> tuple[dict, Decimal]:
    return ({(a["ad_variant_id"], a["scope"]["scope_id"]): Decimal(a["allocation_usd"])
             for a in decode(row["allocations_json"])}, Decimal(row["unallocated_budget_usd"]))


def compare_allocations(rows: dict, baseline: Path | None) -> dict | None:
    if baseline is None:
        return None
    with baseline.open(encoding="utf-8", newline="") as stream:
        entries = list(csv.DictReader(stream, strict=True))
    previous = {item["case_id"]: item for item in entries}
    if len(entries) != len(previous) or previous.keys() != rows.keys():
        raise ValueError("Baseline case IDs must match the final scored IDs exactly")
    changes = {}
    for key, row in rows.items():
        if _amounts(row) != _amounts(previous[key]):
            changes[key] = {"previous": decode(previous[key]["allocations_json"]),
                            "current": decode(row["allocations_json"]),
                            "previous_balance_usd": previous[key]["unallocated_budget_usd"],
                            "current_balance_usd": row["unallocated_budget_usd"],
                            "evidence_refs": decode(row["evidence_refs_json"]), "rationale": row["rationale"]}
    return dict(baseline_filename=baseline.name, baseline_sha256=digest(baseline),
                changed=len(changes), unchanged=len(rows) - len(changes), changes=changes)


def verify_run(engine, root: Path = ROOT, baseline: Path | None = None) -> dict:
    manifest_path = root / MANIFEST
    manifest = read_json(manifest_path)
    ids = tuple(engine.scored)
    run_id = manifest["run_id"]
    if not re.fullmatch(r"\d{8}T\d{6}Z-[0-9a-f]{10}", run_id):
        raise ValueError("invalid producing run ID")
    if len(ids) != 500 or (manifest["case_count"], manifest["case_ids"]) != (500, list(ids)):
        raise ValueError("the manifest must cover the 500 input IDs exactly")
    path, traces = root / CSV, root / TRACES
    if digest(path) != manifest["output_sha256"]:
        raise ValueError("output.csv differs from the producing run")
    if input_fingerprint(engine.config.dataset) != manifest["dataset"]:
        raise ValueError("the dataset differs from the run inputs")
    if digest(root / OBSERVATIONS) != manifest["media_observations_sha256"]:
        raise ValueError("reviewed media observations differ from the run inputs")
    rows = read_final_csv(path, engine.config.dataset / "output.csv", ids)
    files = {p.stem: p for p in traces.glob("*.json")}
    if files.keys() != rows.keys() or manifest["trace_sha256"].keys() != rows.keys():
        raise ValueError("trace IDs, manifest IDs and CSV IDs differ")
    parsed_traces = {}
    totals = Counter(calls=0, input_tokens=0, output_tokens=0, estimated_cost_usd=0)
    providers, models = set(), set()
    for key, file in files.items():
        if digest(file) != manifest["trace_sha256"][key]:
            raise ValueError(f"{key} trace differs from the producing run")
        trace = read_json(file)
        parsed_traces[key] = trace
        use = trace["runtime_usage"]
        providers.update(use["providers"])
        models.update(use["models"])
        totals.update({field: use[field] for field in totals})
    usage = {**dict(totals), "providers": sorted(providers), "models": sorted(models)}
    if usage != manifest["runtime_usage"]:
        raise ValueError("trace usage counters do not match the producing manifest")
    if any(totals.values()) or providers or models:
        raise ValueError("This release declares a model-free runtime. Reconcile nonzero usage before reporting.")

    replay = replay_rows(engine, rows, traces, {}, run_id=run_id)
    if replay["coverage_errors"] or replay["cases"].keys() != rows.keys():
        raise ValueError(f"Scored replay did not reconcile case coverage: {replay['coverage_errors']}")
    if digest(path) != manifest["output_sha256"] or any(
            digest(file) != manifest["trace_sha256"][key] for key, file in files.items()):
        raise ValueError("The CSV or traces changed during replay")
    comparison = compare_allocations(rows, baseline)
    for key, verdict in replay["cases"].items():
        flags = parsed_traces[key]["review_flags"]
        if not isinstance(flags, list) or not all(isinstance(flag, str) for flag in flags):
            raise ValueError("invalid per-case review flags")
        verdict["review_flags"] = sorted(set(flags))
        verdict["report_verdict"] = ("Fail" if verdict["verdict"] != "passed"
                                     else "Pass with review" if flags else "Pass")
    counts = Counter(entry["report_verdict"] for entry in replay["cases"].values())
    replay.update(run_id=run_id, output_sha256=manifest["output_sha256"],
                  manifest_sha256=digest(manifest_path), trace_count=len(files),
                  verdict_counts={k: counts[k] for k in ("Pass", "Pass with review", "Fail")},
                  runtime_usage=usage, baseline=comparison)
    reports = root / EVALUATION
    write_report(reports / "evaluation.md", evaluation_md(manifest, replay, rows, parsed_traces))
    write_report(reports / "usage_report.md", usage_md(manifest, usage))
    replay["report_sha256"] = {name: digest(reports / name) for name in ("evaluation.md", "usage_report.md")}
    write_json(reports / "final_verdicts.json", replay)
    return {k: v for k, v in replay.items() if k != "cases"}
