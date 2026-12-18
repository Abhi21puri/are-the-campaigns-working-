"""Render the evaluated run's per-case findings and runtime accounting."""

from collections import Counter
from decimal import Decimal
from .diagnostic_replay import decode

_GUIDANCE = {
    "assignment_reconciliation": "cross-delivery assignment reconciliation",
    "pending_or_missing_eligible_evidence": "pending or missing eligible cohort evidence",
    "benchmark_question": "benchmark comparability and explanation",
    "funnel_or_comparison_question": "additional funnel or comparative explanation",
    "test_design_or_followup": "test design lacks a currently cleared baseline",
}


def write_report(path, text: str) -> None:
    temporary = path.with_suffix(".md.tmp")
    temporary.write_text(text.rstrip() + "\n", encoding="utf-8", newline="\n")
    temporary.replace(path)


def _cell(text: str) -> str:
    return text.replace("|", r"\|").replace("\r", " ").replace("\n", " ")


def _value(metric) -> str:
    value = metric["value"]
    return f"{value:.2f}" if value is not None else metric["status"]


def _per_case(row, trace, verdict) -> tuple[str, str, str]:
    books = trace["bookings"]
    metrics = {m["delivery_ids"][0]: m for m in decode(row["decision_metrics_json"])}
    facts = []
    checks = []
    for b in books:
        m = metrics[b["delivery_id"]]
        validated = m.get("pooled_decision", m)
        primary, secondary = validated["primary"], validated["secondary"]
        facts.extend((b["delivery_id"], *primary["source_ids"], *secondary["source_ids"]))
        check = (f'{b["ad_id"]}/{b["scope_id"]} USD {b["amount_usd"]:.2f}, '
                 f'{primary["name"]} {_value(primary)}, secondary {_value(secondary)}')
        bounds = m.get("secondary_bounds")
        projection = m.get("booking_projection")
        if bounds:
            check += f', worst case {bounds["worst_rate_pct"]}%'
        if projection:
            check += f', projected outcomes {projection["outcomes"]}'
            if projection.get("financials"):
                check += f', projected net USD {projection["financials"]["net_usd"]:.2f}'
            if projection.get("combined"):
                check += f', pooled projected rate {projection["combined"]["rate_pct"]:.2f}%'
        checks.append(check)
    if not checks:
        restrictions = sorted({v.replace("_", " ") for item in trace["funding_options"]
                               for v in item["restrictions"] if v != "outside_signed_options"})
        checks.append("Hold all spend" + (f' due to {", ".join(restrictions)}' if restrictions else " under the verified gates"))
        for metric in metrics.values():
            facts.extend((metric["delivery_ids"][0], *metric["secondary"]["source_ids"]))
            if len(facts) >= 4:
                break
    source = f'{trace["request"]["campaign_id"]}, cutoff {trace["request"]["as_of"]}'
    if facts:
        source += f'. {", ".join(dict.fromkeys(facts))}'
    test = next((x for x in trace["creative_analysis"]["proposed"] if x.get("feasibility_status")), None)
    decision = " / ".join(checks) + f'. Rollout remainder USD {trace["unallocated_budget_usd"]:.2f}.'
    if test:
        decision += f' Experiment {test["feasibility_status"]} under the recorded terms.'
    answers = trace.get("question_findings", {})
    flags = [answers[x]["note"] if x in answers else _GUIDANCE.get(x, x.replace("_", " "))
             for x in verdict["review_flags"]]
    if "pending_or_missing_eligible_evidence" in verdict["review_flags"]:
        flags.extend(trace.get("unsettled_evidence", []))
    if "assignment_reconciliation" in verdict["review_flags"]:
        unreconciled = {p["comparison_id"]: p["reason"] for p in trace["arm_reconciliation"].values()
                        if p["status"] == "unverified"}
        flags.extend(f"{key}. {reason}" for key, reason in unreconciled.items())
    result = " / ".join(verdict["errors"] or flags) or "No specific unresolved flag"
    return source, decision, result


def evaluation_md(manifest, replay, rows, traces) -> str:
    counts = replay["verdict_counts"]
    lines = [
        "# Final scored evaluation", "",
        f'Producing run ID {manifest["run_id"]}',
        f'Output CSV SHA-256 {manifest["output_sha256"]}',
        f'Run manifest SHA-256 {replay["manifest_sha256"]}', "",
        f'{replay["passed"]} of {replay["input"]} requests passed automated replay with '
        f'{replay["failed"]} failures. Per-case verdicts include {counts["Pass"]} passes and '
        f'{counts["Pass with review"]} passes with an identified review item.', "",
        "## What the evaluator checks", "",
        "- **Evidence retrieval and cutoff.** The evaluator verifies the brief, scopes, report publication and effective dates, "
        "delivery joins, superseded reports, and cited IDs. It compares trace evidence with cutoff retrieval and checks "
        "the CSV cells against current archive records.",
        "- **Calculations and reasoning.** It replays observed and pooled metrics, pending and zero states, signed financial "
        "terms, quality bounds, arm comparisons, price and setup, and experiment capacity and settlement. It checks source "
        "IDs and the underlying arithmetic used in the creative and comparison evidence.",
        "- **Final decision.** It checks client eligibility, individual and shared caps, the objective and secondary gate, "
        "fixed booking rules and the rollout balance. It checks the decision lead against the CSV and matches the booked options and running balances in the planner traces "
        "to the CSV. Proposed experiment costs do not enter the rollout balance.", "",
        "Pass with review indicates a successful automated replay with a known pending cohort, uncertain comparison, or "
        "client-specific narrative item. Human judgment remains necessary for the adequacy of cached visual observations, "
        "causal interpretation and transferability, creative suitability, and whether each narrative answers all of the "
        "client’s questions. The evaluator does not independently optimize every allocation or certify causal claims.", "",
    ]
    if replay["baseline"]:
        base = replay["baseline"]
        lines.extend([f'Comparison against the selected baseline found {base["unchanged"]} unchanged allocation sets and balances '
                      f'and {base["changed"]} changes. Any changed placements and their evidence appear in '
                      '[final_verdicts.json](final_verdicts.json).', ""])
    review = Counter(flag for item in replay["cases"].values() for flag in item["review_flags"])
    failures = Counter(reason for item in replay["cases"].values() for reason in item["errors"])
    lines.extend(["## Review and failure patterns", "",
                  f"{sum(review.values())} review items across {counts['Pass with review']} passing cases. A case can carry several items.", ""])
    lines.extend(f"- {count} cases with {_GUIDANCE.get(flag, flag.replace('_', ' '))}." for flag, count in review.most_common())
    if failures:
        lines.extend(["", "Automated replay failures", ""])
        lines.extend(f"- {count} occurrences of {reason}" for reason, count in failures.most_common())
    else:
        lines.extend(["", "All automated checks passed."])
    lines.append("")
    lines.extend(["## Per-case verdicts", "",
                  "| Case and trace | Verdict | Evidence and cutoff | Reasoning and decision | Review or failure |",
                  "|---|---|---|---|---|"])
    for key, row in rows.items():
        trace, verdict = traces[key], replay["cases"][key]
        source, decision, result = _per_case(row, trace, verdict)
        fields = (f"[{key}](../scored_traces/{key}.json)", verdict["report_verdict"], source, decision, result)
        lines.append("| " + " | ".join(map(_cell, fields)) + " |")
    return "\n".join(lines)


def usage_md(manifest, usage) -> str:
    count = manifest["case_count"]
    calls = usage["calls"]
    inputs, outputs = usage["input_tokens"], usage["output_tokens"]
    total = inputs + outputs
    cost = Decimal(usage["estimated_cost_usd"])
    return "\n".join([
        "# Final scored run usage", "",
        f'Producing run ID {manifest["run_id"]}',
        f'Output CSV SHA-256 {manifest["output_sha256"]}',
        f"Scored requests {count}", "",
        f'Runtime providers {", ".join(usage["providers"]) or "none"}',
        f'Runtime models {", ".join(usage["models"]) or "none"}', "",
        "| Usage | Total | Average per request |", "|---|---:|---:|",
        f"| Model calls | {calls} | {calls / count:.2f} |",
        f"| Input tokens | {inputs} | {inputs / count:.2f} |",
        f"| Output tokens | {outputs} | {outputs / count:.2f} |",
        f"| Total tokens | {total} | {total / count:.2f} |",
        f"| Estimated cost in USD | {cost:.2f} | {cost / count:.2f} |", "",
        "Pricing basis is inapplicable because the agent made zero runtime model calls. The report sums counters from "
        "the 500 hashed planner traces of the run that generated output.csv.", "",
        "Development-time Codex, media review and tool usage are outside the submitted agent runtime figures.",
    ])
