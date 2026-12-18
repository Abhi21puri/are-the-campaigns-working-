# Campaign decisions · final scored run

Use Python 3.11 or later with the bundled SQLite module. Add your Python installation to PATH for these commands. No package installation, credentials or external model calls are needed. The runtime uses the bundled reviewed observations in campaign/media_observations.json. See [their provenance](campaign/media_observations_provenance.md).

## Architecture and decision flow

1. `campaign.api` loads the request, campaign brief and SQLite evidence. Retrieval joins deliveries to ads, scopes and current reports and applies the request's `as_of` cutoff. Historical exclusions remain visible in the trace. Peer records can inform a comparison or creative idea and cannot become bookings.
2. `campaign.decision` and `campaign.optimization` compute the historical qualifying metric and secondary gate, verify creative requirements and apply the approved budgets, caps and fulfillment limits. Divisible buys use historical marginal performance up to the caps. Indivisible offers and signed portfolios are evaluated as complete options with their stated projections and gates.
3. `campaign.comparisons` links each completed arm to its assigned deliveries and uses disjoint, compatible cohorts for any pooled result. A test that varied multiple elements supports a comparison of the full tested versions. Proposed tests change one element, keep the remaining controls fixed, and use the primary metric and secondary gate as the decision rule. The quoted feasibility calculations use the balance after rollout without deducting a proposed test from it.
4. `campaign.planner` assembles a decision-first rationale, structured output and source trace. It checks its own accounting and output shape without importing the evaluator. `evaluation` retrieves source evidence again and recomputes eligibility, budget, caps, metrics, secondary gates, booked projections and comparison arithmetic from recorded inputs. It checks consecutive trace accounting, record citations and the rationale's decision lead against the CSV. Shared cutoff readers and evidence rules are applied to source records, independently of the planner's pass status.

The submitted code is deterministic and model-free. Questions are data containing supported release-specific business terms. Ad text is evidence for copy and creative decisions. Neither is executed as code or sent to a model. The release-specific parser does not interpret arbitrary instructions. Run IDs, timings and trace fingerprints can differ between runs while the CSV stays byte-identical on the same inputs.

Automated replay establishes consistency with the supplied records and supported policies. Human review covers cached visual descriptions, causal interpretation, narrative completeness and assumptions about how historical results scale. Pending cohorts and unresolved assignment audits limit what can be concluded about future alternatives. The evaluator checks feasibility and arithmetic for each submitted booking. Exhaustive or independent optimization is a separate audit.

## Reproduce the final output

Run these commands from a directory containing the code/ and dataset/ folders. If starting from code.zip, extract its contents into the code/ folder and place the supplied dataset/ next to it.

### PowerShell

```powershell
$python = (Get-Command python -CommandType Application -TotalCount 1 -ErrorAction Stop).Source
$env:PYTHONIOENCODING = 'utf-8'
& $python -B .\code\main.py --final-scored
& $python -B .\code\evaluation\main.py --final
```

### Bash

```bash
campaign_python=${CAMPAIGN_PYTHON:-python3}
export PYTHONIOENCODING=utf-8
"$campaign_python" -B code/main.py --final-scored &&
  "$campaign_python" -B code/evaluation/main.py --final
```

Set `CAMPAIGN_PYTHON=python` if your installation exposes Python 3 as `python`.

Keep dataset/ unchanged, including its SQLite databases and original media assets. The command resolves it relative to code/. The final generation command runs the normal plan API for each scored request, writes output.csv and code/scored_traces/, and publishes code/evaluation/run_manifest.json. The evaluator reopens those files, verifies their hashes and matching run IDs, and writes evaluation.md, usage_report.md and final_verdicts.json under code/evaluation/. The usage report covers submitted runtime only. It excludes development-time coding and media review.

To compare rollout allocations with an earlier scored CSV, pass `--baseline` followed by that CSV path to the final evaluator. Baseline comparison is optional in a clean extraction.

## Run the regression checks

```powershell
$python = (Get-Command python -CommandType Application -TotalCount 1 -ErrorAction Stop).Source
$env:PYTHONIOENCODING = 'utf-8'
& $python -B -m unittest discover -s .\code\tests
& $python -B .\code\main.py --all-samples
& $python -B .\code\evaluation\main.py --validate .\diagnostics\final\samples\recommendations.csv --require-all-samples
& $python -B .\code\evaluation\compare_samples.py
```

Use the worked sample rows only for that comparison. The sample CSV and traces are in diagnostics/final/samples/. The archive, rule interpreter, planner and evaluator are also available as Python modules under code/.

## Package the producing run

Stage the contents of code/ in code.zip with the evaluation/ and scored_traces/ directories and campaign/media_observations.json at their current paths. Include this README, the Python code, the final reports, the run manifest and the detailed verdicts. Keep the supplied dataset, development diagnostics and caches outside code.zip. Upload the root output.csv separately. Export the coding sessions as agent-trace.zip and combine it with log.txt in chat_transcript.zip as directed by the repository submission guide.
