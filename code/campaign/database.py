"""Small read-only SQLite snapshots, indexed once per engine."""

from collections import defaultdict
from contextlib import closing
from dataclasses import fields
from datetime import date
from decimal import Decimal, InvalidOperation
import sqlite3
from typing import Callable, Iterable, TypeVar

from .config import Config, EvidenceError
from .records import Ad, Assignment, Delivery, Limit, Outcome, Scope, Secondary, Segment

T = TypeVar("T")
K = TypeVar("K")

# SQL identifiers come only from this fixed schema and the record classes.
_TABLES = {
    Ad: "ads", Scope: "case_scopes", Delivery: "delivery_report",
    Outcome: "outcome_reports", Secondary: "secondary_reports", Limit: "ad_limits",
    Assignment: "ab_tests", Segment: "video_segment_metrics",
}
_DATES = {"delivery_date", "reported_on", "settles_on", "effective_on"}


def read_table(config: Config, model: type[T], *, match: tuple[str, str] | None = None) -> tuple[T, ...]:
    """Scan in primary key order, or bind a single lookup for targeted checks."""
    if model not in _TABLES:
        raise EvidenceError("Unknown database model")
    table = _TABLES[model]
    path = config.dataset / f"{table}.sqlite"
    names = [field.name for field in fields(model)]
    keys = names[:3] if model is Assignment else names[:1]
    where, params = "", ()
    if match is not None:
        column, value = match
        if column not in names:
            raise EvidenceError(f"Unknown filter column for {table}")
        where, params = f' WHERE "{column}" = ?', (value,)
    sql = f"SELECT {', '.join(names)} FROM {table}{where} ORDER BY {', '.join(keys)}"
    result: list[T] = []
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("PRAGMA query_only = ON")
            db.execute("PRAGMA trusted_schema = OFF")
            for row in db.execute(sql, params):
                values = dict(zip(names, row))
                for name, value in values.items():
                    if value is None:
                        continue
                    if name in _DATES:
                        values[name] = date.fromisoformat(value)
                    elif name.endswith("_usd"):
                        values[name] = Decimal(str(value))
                result.append(model(**values))
    except (sqlite3.Error, ValueError, InvalidOperation, TypeError) as exc:
        raise EvidenceError(f"Cannot read {table}: {exc}") from exc
    return tuple(result)


def grouped(rows: Iterable[T], key: Callable[[T], K]) -> dict[K, tuple[T, ...]]:
    groups: dict[K, list[T]] = defaultdict(list)
    for row in rows:
        groups[key(row)].append(row)
    return {k: tuple(v) for k, v in groups.items()}


class Archive:
    """Keep separate indexes so one-to-many joins never multiply delivery spend."""

    def __init__(self, config: Config):
        self.ads = {ad.ad_id: ad for ad in read_table(config, Ad)}
        self.scopes = {s.scope_id: s for s in read_table(config, Scope)}
        self.deliveries = {d.delivery_id: d for d in read_table(config, Delivery)}
        self.by_case = grouped(self.scopes.values(), lambda s: s.case_id)
        self.by_scope = grouped(self.deliveries.values(), lambda d: d.scope_id)
        self.peers = grouped((ad for ad in self.ads.values() if ad.ad_source == "peer"),
                             lambda ad: ad.campaign_id)
        self.detached = grouped((d for scope in self.by_case.get(None, ())
                                 for d in self.by_scope.get(scope.scope_id, ())), lambda d: d.ad_id)
        self.outcomes = grouped(read_table(config, Outcome), lambda x: x.delivery_id)
        self.secondary = grouped(read_table(config, Secondary), lambda x: x.delivery_id)
        self.limits = grouped(read_table(config, Limit), lambda x: (x.scope_id, x.ad_id))
        self.assignments = grouped(read_table(config, Assignment), lambda x: x.delivery_id)
        self.segments = grouped(read_table(config, Segment), lambda x: x.delivery_id)
        self.asset_errors: dict[str, str] = {}
        for asset in sorted({path for ad in self.ads.values() for path in ad.assets}):
            try:
                config.media_file(asset)
            except (EvidenceError, OSError, ValueError) as exc:
                self.asset_errors[asset] = str(exc)

    def relationship_errors(self, cases: dict[str, str]) -> tuple[str, ...]:
        """Audit raw foreign keys separately from normal missing observations."""
        errors = []
        for scope in self.scopes.values():
            if scope.case_id is not None and scope.case_id not in cases:
                errors.append(f"{scope.scope_id}: missing request")
        for delivery in self.deliveries.values():
            scope = self.scopes.get(delivery.scope_id)
            ad = self.ads.get(delivery.ad_id)
            if not scope or not ad:
                errors.append(f"{delivery.delivery_id}: missing scope or ad")
            elif scope.case_id and cases.get(scope.case_id) != ad.campaign_id:
                errors.append(f"{delivery.delivery_id}: campaign mismatch")
            elif (scope.case_id is None) != (ad.ad_source == "peer"):
                errors.append(f"{delivery.delivery_id}: inconsistent ad source")
        pairs = {(d.scope_id, d.ad_id) for d in self.deliveries.values()}
        for pair in sorted(self.limits.keys() - pairs):
            errors.append(f"{pair}: limit without placement")
        for name in ("outcomes", "secondary", "assignments", "segments"):
            for key in sorted(getattr(self, name).keys() - self.deliveries.keys()):
                errors.append(f"{name}: missing {key}")
        return tuple(errors)
