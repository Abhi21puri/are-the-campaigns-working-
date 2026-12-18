"""Run the retrieval audit or independently validate sample and scored diagnostics."""

import argparse
import csv
from collections import Counter
import json
from pathlib import Path
import sys
from time import perf_counter

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from campaign import Config, EvidenceEngine, EvidenceError
from campaign.config import MissingBrief
from campaign.records import CaseEvidence, Retrieval, Status
from evaluation.validation import FIELDS, validate_row


def verify_case(case: CaseEvidence) -> None:
    """Recheck boundaries directly on the returned records, including peer data."""
    request = case.request
    cutoff = request.as_of
    scopes = case.eligible_scopes + case.excluded_scopes
    scope_ids = {s.scope_id for s in scopes}
    peer_ids = {s.scope_id for s in case.peer_scopes}
    ads = {a.ad_id: a for a in case.ads}
    pairs = {(p.scope_id, p.ad_id) for p in case.placements}
    eligible_ids = {s.scope_id for s in case.eligible_scopes}
    if any(s.eligible != 1 or s.max_spend_usd == 0 for s in case.eligible_scopes):
        raise EvidenceError("Ineligible or closed scope in eligible set")
    if (case.brief.campaign_id != request.campaign_id or any(s.case_id != request.case_id for s in scopes)
            or any(s.case_id is not None for s in case.peer_scopes)
            or any(a.campaign_id != request.campaign_id for a in case.ads)):
        raise EvidenceError("Cross-case evidence")
    if len(pairs) != len(case.placements) or pairs != {
            (x.delivery.scope_id, x.delivery.ad_id) for x in case.deliveries}:
        raise EvidenceError("Unexpected or repeated ad/scope pair")
    for p in case.placements:
        if p.limit and ((p.limit.scope_id, p.limit.ad_id) != (p.scope_id, p.ad_id)
                        or max(p.limit.reported_on, p.limit.effective_on) > cutoff):
            raise EvidenceError("Inapplicable limit")
        if p.candidate and (p.scope_id not in eligible_ids or ads[p.ad_id].ad_source != "campaign"
                            or (p.limit and (p.limit.max_spend_usd == 0 or p.limit.remaining_capacity == 0))):
            raise EvidenceError("Ineligible candidate")
    if case.shared_cap and case.shared_cap.effective_on > cutoff:
        raise EvidenceError("Future shared cap")
    seen = set()
    for client, records in ((True, case.deliveries), (False, case.peer_deliveries)):
        for item in records:
            d = item.delivery
            if d.delivery_id in seen or d.delivery_date > cutoff:
                raise EvidenceError("Duplicate or future delivery")
            seen.add(d.delivery_id)
            if (d.scope_id not in (scope_ids if client else peer_ids)
                    or ads[d.ad_id].ad_source != ("campaign" if client else "peer")):
                raise EvidenceError("Delivery outside its authorized source")
            if item.qualifying.report and (item.qualifying.report.event != request.success_event
                                           or item.qualifying.report.stage != "outcome"):
                raise EvidenceError("Wrong qualifying outcome")
            if item.secondary.report and item.secondary.report.metric != request.secondary_metric:
                raise EvidenceError("Wrong secondary metric")
            facts = (item.qualifying, item.secondary, *item.funnel,
                     *item.other_outcomes, *item.other_secondary)
            reports = [obs.report for obs in facts if obs.report is not None]
            for row in [*reports, *item.assignments, *item.segments]:
                if row.reported_on > cutoff or row.delivery_id != d.delivery_id:
                    raise EvidenceError("Report outside its delivery or cutoff")


def summarize(result: Retrieval) -> Counter:
    evidence = result.evidence
    verify_case(evidence)
    evidence.to_json()  # Verify the entire tree, including Decimal, status and null values.
    stats = Counter(successful=1, deliveries=len(evidence.deliveries),
                    peer_delivery_uses=len(evidence.peer_deliveries),
                    peer_cases=int(bool(evidence.peer_deliveries)),
                    shared_caps=int(evidence.shared_cap is not None),
                    scopes_without_delivery=sum("no visible deliveries" in w for w in evidence.warnings))
    eligible = {s.scope_id for s in evidence.eligible_scopes}
    stats["eligible_scopes_without_delivery"] = len(
        eligible - {item.delivery.scope_id for item in evidence.deliveries})
    stats["eligible_missing_reports"] = 0
    pending = False
    for item in evidence.deliveries:
        for category, obs in (("outcome", item.qualifying), ("secondary", item.secondary)):
            stats[f"{category}_{obs.status}"] += 1
            if obs.status == Status.PENDING:
                pending = True
            if obs.report is None:
                stats[f"{category}_missing"] += 1
                stats["eligible_missing_reports"] += int(item.delivery.scope_id in eligible)
        stats["partial_funnel_reports"] += sum(x.status == Status.PARTIAL for x in item.funnel)
        stats["ab_assignments"] += len(item.assignments)
        stats["video_segments"] += len(item.segments)
    stats["cases_with_pending"] = int(pending)
    for source in result.excluded:
        stats[f"{source.table}_{source.reason}"] += 1
    stats["current_limits"] = sum(p.limit is not None for p in evidence.placements)
    return stats


def audit(engine: EvidenceEngine) -> dict:
    archive = engine.archive
    campaigns = {key: r.campaign_id for split in (engine.samples, engine.scored)
                 for key, r in split.items()}
    errors = archive.relationship_errors(campaigns)
    versions = {}
    for name, groups, field in (("outcome", archive.outcomes, "event"),
                                ("secondary", archive.secondary, "metric")):
        records = [r for rows in groups.values() for r in rows]
        frequencies = Counter((r.delivery_id, getattr(r, field)) for r in records)
        versions[name] = {
            "multi_version_series": sum(n > 1 for n in frequencies.values()),
            "extra_snapshots": len(records) - len(frequencies),
            "duplicate_series_dates": len(records) - len({
                (r.delivery_id, getattr(r, field), r.reported_on) for r in records}),
        }
    versions["limits"] = {
        "multi_version_pairs": sum(len(rows) > 1 for rows in archive.limits.values()),
        "extra_versions": sum(len(rows) - 1 for rows in archive.limits.values()),
    }
    report = {
        "relationship_errors": errors,
        "missing_briefs": sorted(set(campaigns.values()) - engine.briefs.keys()),
        "asset_errors": len(archive.asset_errors),
        "archive_versions": versions,
        "failures": {},
    }
    totals = Counter()
    for name, requests in (("sample", engine.samples), ("scored", engine.scored)):
        started = perf_counter()
        stats = Counter(processed=len(requests), successful=0, technical_failures=0,
                        missing_brief_cases=0, outcome_missing=0, secondary_missing=0,
                        outcome_pending=0, secondary_pending=0)
        for case_id in requests:
            try:
                stats.update(summarize(engine.retrieve(case_id)))
            except MissingBrief as exc:
                stats["missing_brief_cases"] += 1
                report["failures"][case_id] = str(exc)
            except Exception as exc:
                # Isolate one bad request while retaining a failing process exit code.
                stats["technical_failures"] += 1
                report["failures"][case_id] = f"{type(exc).__name__}: {exc}"
        totals.update(stats)
        report[name] = dict(stats, seconds=round(perf_counter() - started, 4))
    report["total"] = dict(totals)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--validate", type=Path, help="Diagnostic sample CSV")
    mode.add_argument("--final", action="store_true", help="Independently replay root output.csv and write both final reports")
    mode.add_argument("--diagnostic-dir", type=Path, help="Scored diagnostics containing CSV, traces and failures")
    parser.add_argument("--require-all-samples", action="store_true")
    parser.add_argument("--baseline", type=Path, help="Optional earlier scored CSV for final allocation comparison")
    args = parser.parse_args()
    start = perf_counter()
    try:
        engine = EvidenceEngine(Config(args.dataset) if args.dataset else None)
        if args.final:
            from evaluation.final_run import verify_run

            result = verify_run(engine, baseline=args.baseline)
            print(json.dumps(result, indent=2))
            return int(bool(result["failed"]))
        if args.diagnostic_dir:
            from evaluation.diagnostic_replay import replay_diagnostics
            from campaign.scored_diagnostics import write_json

            report = replay_diagnostics(engine, args.diagnostic_dir)
            write_json(args.diagnostic_dir / "evaluation.json", report)
            print(json.dumps({k: v for k, v in report.items() if k != "cases"}, indent=2))
            return int(bool(report["failed"] or report["missing"] or report["execution_errors"]
                            or report["coverage_errors"]))
        if args.validate:
            errors, seen = [], set()
            if b"\r" in args.validate.read_bytes():
                errors.append("Expected LF line endings")
            with args.validate.open(encoding="utf-8", newline="") as stream:
                reader = csv.DictReader(stream, strict=True)
                if tuple(reader.fieldnames or ()) != FIELDS:
                    errors.append(f"Incorrect header {reader.fieldnames}, expected {FIELDS}")
                for row in reader:
                    key = row.get("case_id")
                    if key in seen or key not in engine.samples:
                        errors.append(f"{key}: expected unique sample case ID")
                        continue
                    seen.add(key)
                    errors.extend(validate_row(engine, key, row))
            if not seen:
                errors.append("No sample records")
            if args.require_all_samples and seen != set(engine.samples):
                errors.append(f"Missing samples {sorted(set(engine.samples) - seen)}")
            print(json.dumps({"checked": len(seen), "errors": errors}, indent=2))
            return int(bool(errors))
        loaded = perf_counter()
        report = audit(engine)
    except (EvidenceError, OSError, csv.Error, ValueError) as exc:
        parser.error(str(exc))
    report["load_seconds"] = round(loaded - start, 4)
    report["elapsed_seconds"] = round(perf_counter() - start, 4)
    print(json.dumps(report, indent=2, sort_keys=True))
    return int(any(report[k] for k in ("failures", "relationship_errors", "asset_errors", "missing_briefs")))


if __name__ == "__main__":
    raise SystemExit(main())
