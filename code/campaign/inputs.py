"""Load separate request lists and index briefs by the IDs in their contents."""

import csv
from dataclasses import fields
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re

from .config import Config, EvidenceError
from .records import Brief, Request, SharedCap


def load_requests(path: Path) -> dict[str, Request]:
    records: dict[str, Request] = {}
    optional = {"outcome_value_usd", "incentive_cost_usd"}
    names = [field.name for field in fields(Request)]
    try:
        with path.open(encoding="utf-8-sig", newline="") as stream:
            rows = csv.DictReader(stream, strict=True)
            if sorted(rows.fieldnames or []) != sorted(names):
                raise EvidenceError(f"Unexpected columns in {path.name}")
            for row in rows:
                if None in row or any(v is None or (not v.strip() and k not in optional)
                                     for k, v in row.items()):
                    raise EvidenceError(f"Malformed request in {path.name} line {rows.line_num}")
                values = dict(row)
                for name in ("as_of", "decision_deadline"):
                    values[name] = date.fromisoformat(row[name])
                for name in ("budget_usd", "secondary_limit_pct", *sorted(optional)):
                    number = Decimal(row[name]) if row[name].strip() else None
                    if number is not None and not number.is_finite():
                        raise EvidenceError(f"Invalid {name} in {path.name}")
                    values[name] = number
                request = Request(**values)
                if request.case_id in records:
                    raise EvidenceError(f"Duplicate request {request.case_id}")
                if (request.secondary_operator not in {"<=", ">="}
                        or request.decision_deadline < request.as_of or request.budget_usd < 0
                        or request.budget_usd != request.budget_usd.quantize(Decimal(".01"))
                        or any(values[name] is not None and values[name] < 0 for name in optional)
                        or request.objective not in {"cost_per_outcome", "net_value", "max_confirmed_outcomes"}
                        or not 0 <= request.secondary_limit_pct <= 100):
                    raise EvidenceError(f"Invalid request terms for {request.case_id}")
                records[request.case_id] = request
    except (OSError, ValueError, InvalidOperation, csv.Error) as exc:
        raise EvidenceError(f"Cannot parse {path.name}: {exc}") from exc
    if not records:
        raise EvidenceError(f"No requests in {path.name}")
    return records


def load_briefs(config: Config) -> dict[str, Brief]:
    briefs: dict[str, Brief] = {}
    try:
        for path in sorted((config.dataset / "campaign_briefs").glob("*.md")):
            text = path.read_text(encoding="utf-8-sig")
            ids = re.findall(r"\*\*Campaign ID\*\*\s+`(campaign_\d+)`", text)
            total = re.search(r"\*\*Total budget\*\* USD (\d+)", text)
            tests = re.search(r"\*\*Testing allowance\*\* Up to USD (\d+)", text)
            if len(ids) != 1 or ids[0] in briefs or not total or not tests:
                raise EvidenceError(f"Invalid or duplicate brief in {path.name}")
            briefs[ids[0]] = Brief(ids[0], path.relative_to(config.dataset).as_posix(),
                                   text, Decimal(total[1]), Decimal(tests[1]))
    except (OSError, UnicodeError) as exc:
        raise EvidenceError(f"Cannot read campaign briefs: {exc}") from exc
    return briefs


def current_shared_cap(request: Request) -> SharedCap | None:
    """Only parse the supplied explicit, dated shared-cap format."""
    clause = re.search(r"shared cap covers (ad_\d+) and (ad_\d+) together", request.question, re.I)
    if not clause:
        return None
    entries = re.findall(
        r"shared cap published and effective on (\d{4}-\d{2}-\d{2}) (?:was|is) \$(\d+(?:\.\d+)?)",
        request.question, re.I,
    )
    try:
        terms = [(date.fromisoformat(day), Decimal(amount)) for day, amount in entries]
    except ValueError as exc:
        raise EvidenceError(f"Invalid cap date for {request.case_id}") from exc
    active = [term for term in terms if term[0] <= request.as_of]
    if not active:
        return None
    day, amount = max(active, key=lambda term: term[0])
    return SharedCap(request.case_id, clause.groups(), day, amount)
