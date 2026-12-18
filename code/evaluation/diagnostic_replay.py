"""Reopen run artifacts and issue allocation, trace and coverage verdicts."""

from collections import Counter
import csv
from decimal import Decimal
import json
from pathlib import Path
import re
from time import perf_counter

from campaign.api import EvidenceEngine
from campaign.output import encode
from .validation import FIELDS, validate_row


def unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def invalid_constant(value):
    raise ValueError(f"non-finite value {value}")


def decode(text):
    return json.loads(text, parse_float=Decimal, parse_constant=invalid_constant,
                      object_pairs_hook=unique_pairs)


def read_json(path: Path):
    raw = path.read_bytes()
    if b"\r" in raw or raw.startswith(b"\xef\xbb\xbf"):
        raise ValueError(f"{path.name} must use UTF-8 without BOM and LF")
    return decode(raw.decode("utf-8"))


def exported(item):
    return decode(encode(item))


def trace_errors(engine: EvidenceEngine, row: dict, trace: dict) -> list[str]:
    key = row["case_id"]
    retrieval = engine.retrieve(key)
    case = retrieval.evidence
    problems = []
    expected = {
        "case_id": key, "request": exported(case.request), "split": "scored",
        "brief": case.brief.path, "qualification": case.brief.qualification,
        "sources": exported(case.sources), "excluded_sources": exported(retrieval.excluded),
        "shared_cap": exported(case.shared_cap),
    }
    for field, value in expected.items():
        if trace.get(field) != value:
            problems.append(f"trace {field} differs from the current evidence")
    # The raw-record row validator establishes the amounts and metric values.
    # These cross-checks confirm exactly which evidence and decisions the trace records.
    entries = {x["delivery_ids"][0]: x for x in decode(row["decision_metrics_json"])}
    candidate_ids = []
    observations = {x.delivery.delivery_id: x for x in case.deliveries}
    placements = {(x.scope_id, x.ad_id): x for x in case.placements}
    scopes = {x.scope_id: x for x in (*case.eligible_scopes, *case.excluded_scopes)}
    for candidate in trace["candidates"]:
        delivery_id = candidate["delivery_id"]
        candidate_ids.append(delivery_id)
        if delivery_id not in observations or delivery_id not in entries:
            problems.append(f"trace unexpected delivery {delivery_id}")
            continue
        observation = observations[delivery_id]
        delivery = observation.delivery
        placement = placements[(delivery.scope_id, delivery.ad_id)]
        metric = entries[delivery_id]
        financials = metric.get("historical_finance")
        audit = metric.get("additional_audit")
        for name, expected_value in (("ad_id", delivery.ad_id), ("scope", exported(scopes[delivery.scope_id])),
                                     ("placement", exported(placement)), ("primary", metric["primary"]),
                                     ("secondary", metric["secondary"]), ("historical", financials), ("audit", audit),
                                     ("clearance", metric.get("creative_clearance")), ("bounds", metric.get("secondary_bounds")),
                                     ("structural_eligibility", placement.candidate)):
            if candidate.get(name) != expected_value:
                problems.append(f"{delivery_id} trace {name} differs from evidence or CSV")
        candidate_evidence = candidate["evidence"]
        canonical = exported(observation)
        for name in canonical:
            if name != "qualifying" and candidate_evidence.get(name) != canonical[name]:
                problems.append(f"{delivery_id} trace {name} changed a source observation")
        observed = candidate_evidence["qualifying"]
        if observed.get("report") != canonical["qualifying"]["report"]:
            problems.append(f"{delivery_id} trace qualifying report differs from retrieved evidence")
        if (observed.get("status") != canonical["qualifying"]["status"] and
                not (metric["primary"]["status"] == "partial_window" and
                     observed.get("status") == "partial_window" and observed.get("reason") == "attribution_window_open")):
            problems.append(f"{delivery_id} trace qualifying status is inconsistent")
    if Counter(candidate_ids) != Counter(observations.keys()) or set(candidate_ids) != entries.keys():
        problems.append("trace delivery ID coverage differs from the case")
    amounts = [(o["ad_variant_id"], o["scope"]["scope_id"], o["allocation_usd"])
               for o in decode(row["allocations_json"])]
    booked = []
    remaining = case.request.budget_usd
    scope_spend = Counter()
    group_spend = Decimal(0)
    funded = set()
    for item in trace["bookings"]:
        ad, scope, amount, delivery_id = (item[k] for k in ("ad_id", "scope_id", "amount_usd", "delivery_id"))
        booked.append((ad, scope, amount))
        remaining -= amount
        scope_spend[scope] += amount
        maximum = scopes[scope].max_spend_usd
        cap = case.shared_cap
        if cap and ad in cap.ad_ids:
            group_spend += amount
        if (item["remaining_usd"] != remaining or
                item["scope_room_usd"] != (maximum - scope_spend[scope] if maximum is not None else None) or
                item["shared_room_usd"] != (cap.amount_usd - group_spend if cap else None)):
            problems.append(f"trace running balances differ for {ad} {scope}")
        metric = entries.get(delivery_id)
        if (not metric or (metric["ad_variant_id"], metric["scope"]["scope_id"]) != (ad, scope)
                or item["projection"] != metric.get("booking_projection")):
            problems.append(f"trace funded evidence differs for {ad} {scope}")
        if metric and (item.get("pooled_delivery_ids") != (
                metric["pooled_decision"]["roster"]["delivery_ids"] if "pooled_decision" in metric else None)):
            problems.append(f"trace pooled deliveries differ for {ad} {scope}")
        funded.add(delivery_id)
    if booked != amounts or trace.get("unallocated_budget_usd") != Decimal(row["unallocated_budget_usd"]):
        problems.append("trace allocations or final balance do not match the CSV row")
    if funded != {c["delivery_id"] for c in trace["candidates"] if c["decision"] == "funded"}:
        problems.append("trace funded-candidate flags differ from booked deliveries")
    from campaign.decision_evidence import reconcile
    if trace.get("arm_reconciliation") != exported(reconcile(case)):
        problems.append("trace arm reconciliation differs from the cutoff evidence")
    analysis = trace.get("creative_analysis", {})
    questions = trace.get("question_findings", {})
    references = {item["source_id"]: item["detail"] for item in decode(row["evidence_refs_json"])}
    if (any(answer["note"] not in row["rationale"] or type(answer["resolved"]) is not bool for answer in questions.values())
            or any(references.get(key) != detail for key, detail in trace.get("question_sources", {}).items())):
        problems.append("trace question findings or citations differ from the submitted rationale")
    if (analysis.get("recommendations") != decode(row["creative_recommendations_json"]) or
            [*analysis.get("completed", ()), *analysis.get("proposed", ())] != decode(row["comparisons_json"])):
        problems.append("trace creative or comparison outputs differ from the CSV row")
    if trace.get("rationale") != row["rationale"]:
        problems.append("trace rationale differs from the CSV row")
    if (not isinstance(trace["unfinished"], list) or not all(isinstance(x, str) for x in trace["unfinished"])
            or trace["support"] != ("partial" if trace["unfinished"] else "full")):
        problems.append("trace requirement coverage flags are inconsistent")
    usage = trace["runtime_usage"]
    if (not isinstance(usage["providers"], list) or not all(isinstance(x, str) for x in usage["providers"]) or
            any(type(usage[k]) is not int or usage[k] < 0 for k in ("calls", "input_tokens", "output_tokens")) or
            type(usage["estimated_cost_usd"]) not in (int, Decimal) or usage["estimated_cost_usd"] < 0 or
            type(trace["elapsed_seconds"]) not in (int, Decimal) or trace["elapsed_seconds"] < 0):
        problems.append("invalid trace timings or usage counters")
    return problems


def replay_diagnostics(engine: EvidenceEngine, directory: Path) -> dict:
    start = perf_counter()
    errors = []
    rows = {}
    seen = set()
    with (directory / "recommendations.csv").open(encoding="utf-8", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        if tuple(reader.fieldnames or ()) != FIELDS:
            errors.append(f"Incorrect CSV columns {reader.fieldnames}")
        for row in reader:
            key = row.get("case_id")
            if key in seen or key not in engine.scored:
                errors.append(f"Duplicate or unexpected CSV case ID {key!r}")
            else:
                rows[key] = row
            seen.add(key)
    if b"\r" in (directory / "recommendations.csv").read_bytes():
        errors.append("Expected LF line endings in the CSV")
    failures = read_json(directory / "failures.json")
    return replay_rows(engine, rows, directory / "traces", failures, errors, start=start)


def replay_rows(engine: EvidenceEngine, rows: dict, traces: Path, failures: dict,
                errors: list[str] | None = None, *, run_id: str | None = None,
                start: float | None = None) -> dict:
    start = perf_counter() if start is None else start
    errors = list(errors or ())
    if not isinstance(failures, dict):
        raise ValueError("failures.json must be an object keyed by case ID")
    expected = set(engine.scored)
    if expected != rows.keys() | failures.keys() or rows.keys() & failures.keys():
        errors.append("Generated IDs and execution errors must account for every input exactly once")
    trace_files = {path.stem for path in traces.glob("*.json")}
    if trace_files != rows.keys():
        errors.append("Trace IDs must match generated CSV IDs exactly")
    by_case = {}
    for key, request in engine.scored.items():
        if key in failures:
            error = failures[key]
            if (not isinstance(error, dict) or error.get("objective") != request.objective or
                    not all(isinstance(error.get(x), str) for x in ("type", "message")) or not error["type"]):
                errors.append(f"{key} has an invalid execution error record")
            by_case[key] = dict(verdict="execution_error", objective=request.objective, errors=[error])
            continue
        if key not in rows:
            by_case[key] = dict(verdict="missing", objective=request.objective, errors=["missing CSV row"])
            continue
        row = rows[key]
        row_errors = validate_row(engine, key, row)
        audit_errors = []
        try:
            if not re.fullmatch(r"case_\d+", key):
                raise ValueError(f"unsafe trace case ID {key}")
            trace = read_json(traces / f"{key}.json")
            if run_id is not None and trace.get("scored_run_id") != run_id:
                audit_errors.append("trace run ID differs from the producing run")
            for field in (k for k in FIELDS if k.endswith("_json")):
                decode(row[field])
            if not row_errors:
                audit_errors.extend(trace_errors(engine, row, trace))
            planned_validation = trace["validation"]
            local_errors = planned_validation.get("errors")
            if (planned_validation.get("kind") not in (None, "planner_sanity") or not isinstance(local_errors, list)
                    or not all(isinstance(x, str) for x in local_errors)
                    or planned_validation.get("passed") is not (not local_errors)):
                audit_errors.append("trace planner sanity results are malformed")
        except (ValueError, TypeError, KeyError, IndexError, OSError, ArithmeticError, AttributeError) as exc:
            audit_errors.append(f"{type(exc).__name__}: {exc}")
        if row_errors or audit_errors:
            verdict = "failed"
        else:
            verdict = "passed"
        by_case[key] = dict(verdict=verdict, objective=request.objective, errors=row_errors + audit_errors,
                            row_passed=not row_errors, trace_passed=not audit_errors and not row_errors)
    counts = Counter(item["verdict"] for item in by_case.values())
    objective_counts = {}
    for result in by_case.values():
        objective_counts.setdefault(result["objective"], Counter())[result["verdict"]] += 1
    return dict(input=len(expected), accounted=len(expected & (rows.keys() | failures.keys())),
                generated=len(rows), passed=counts["passed"], failed=counts["failed"],
                execution_errors=counts["execution_error"], missing=counts["missing"],
                coverage_errors=errors, by_objective={k: dict(v) for k, v in objective_counts.items()},
                elapsed_seconds=round(perf_counter()-start, 6), cases=by_case)
