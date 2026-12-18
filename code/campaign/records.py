"""Immutable records. Each fact retains its native ID and joins by that ID."""

from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum
import json
from typing import Literal


class Status(StrEnum):
    CONFIRMED = "confirmed"
    PENDING = "pending"
    UNAVAILABLE = "unavailable"
    PARTIAL = "partial_window"
    PROJECTED = "projected"


@dataclass(frozen=True)
class Request:
    case_id: str
    campaign_id: str
    question: str
    as_of: date
    decision_deadline: date
    budget_usd: Decimal
    objective: str
    success_event: str
    outcome_value_usd: Decimal | None
    incentive_cost_usd: Decimal | None
    secondary_metric: str
    secondary_operator: Literal["<=", ">="]
    secondary_limit_pct: Decimal


@dataclass(frozen=True)
class Brief:
    campaign_id: str
    path: str
    text: str
    total_usd: Decimal
    test_allowance_usd: Decimal

    @property
    def qualification(self) -> str:
        marker = "**Qualifying outcome**"
        return next((line.split(marker, 1)[1].strip() for line in self.text.splitlines()
                     if marker in line), "")


@dataclass(frozen=True)
class SharedCap:
    source_id: str
    ad_ids: tuple[str, ...]
    effective_on: date
    amount_usd: Decimal


@dataclass(frozen=True)
class Ad:
    ad_id: str
    campaign_id: str
    ad_copy: str | None
    cta: str | None
    media_path: str
    ad_source: Literal["campaign", "peer"]
    brand: str

    @property
    def assets(self) -> tuple[str, ...]:
        return tuple(self.media_path.splitlines())


@dataclass(frozen=True)
class Scope:
    scope_id: str
    case_id: str | None
    country: str
    region: str | None
    audience: str
    platform: str
    channel: str
    device: str | None
    os: str | None
    language: str | None
    age_band: str | None
    eligible: int | None
    max_spend_usd: Decimal | None


@dataclass(frozen=True)
class Delivery:
    delivery_id: str
    scope_id: str
    delivery_date: date
    impressions: int
    clicks: int
    interactions: int | None
    video_starts: int | None
    spend_usd: Decimal
    ad_id: str


@dataclass(frozen=True)
class Outcome:
    report_id: str
    delivery_id: str
    event: str
    stage: str
    count: int | None
    reported_on: date
    settles_on: date | None
    measurement_definition: str | None


@dataclass(frozen=True)
class Secondary:
    report_id: str
    delivery_id: str
    metric: str
    numerator: int | None
    denominator: int | None
    window_days: int
    reported_on: date
    settles_on: date | None


@dataclass(frozen=True)
class Limit:
    limit_id: str
    scope_id: str
    ad_id: str
    max_spend_usd: Decimal | None
    remaining_capacity: int | None
    effective_on: date
    reported_on: date
    reason: str


@dataclass(frozen=True)
class Assignment:
    comparison_id: str
    arm_id: str
    delivery_id: str
    assignment_method: str
    changed_element: str
    held_fixed: str
    reported_on: date


@dataclass(frozen=True)
class Segment:
    segment_report_id: str
    delivery_id: str
    segment_start_ms: int
    segment_end_ms: int
    playbacks_at_start: int
    playbacks_at_end: int
    cta_clicks: int | None
    reported_on: date


@dataclass(frozen=True)
class Source:
    table: str
    source_id: str
    reason: str
    delivery_id: str | None = None


@dataclass(frozen=True)
class Observation:
    status: Status
    report: Outcome | Secondary | None
    reason: str


@dataclass(frozen=True)
class Placement:
    scope_id: str
    ad_id: str
    limit: Limit | None
    exclusions: tuple[str, ...]

    @property
    def candidate(self) -> bool:
        """Only structural eligibility. Metrics and creative clearance still apply."""
        return not self.exclusions


@dataclass(frozen=True)
class DeliveryEvidence:
    delivery: Delivery
    qualifying: Observation
    secondary: Observation
    funnel: tuple[Observation, ...]
    other_outcomes: tuple[Observation, ...]
    other_secondary: tuple[Observation, ...]
    assignments: tuple[Assignment, ...]
    segments: tuple[Segment, ...]


@dataclass(frozen=True)
class CaseEvidence:
    request: Request
    split: Literal["sample", "scored"]
    brief: Brief
    shared_cap: SharedCap | None
    ads: tuple[Ad, ...]
    eligible_scopes: tuple[Scope, ...]
    excluded_scopes: tuple[Scope, ...]
    placements: tuple[Placement, ...]
    deliveries: tuple[DeliveryEvidence, ...]
    peer_scopes: tuple[Scope, ...]
    peer_deliveries: tuple[DeliveryEvidence, ...]
    sources: tuple[Source, ...]
    warnings: tuple[str, ...]

    def to_json(self, *, indent: int | None = None) -> str:
        def encode(value: object) -> str | float:
            if isinstance(value, date):
                return value.isoformat()
            if isinstance(value, Decimal):
                return float(value)
            raise TypeError(type(value).__name__)

        payload = asdict(self)
        for row, ad in zip(payload["ads"], self.ads):
            row["assets"] = ad.assets
        for row, booking in zip(payload["placements"], self.placements):
            row["candidate"] = booking.candidate
        return json.dumps(payload, default=encode, allow_nan=False,
                          ensure_ascii=False, indent=indent)


@dataclass(frozen=True)
class Retrieval:
    """Audit metadata stays outside the decision object."""

    evidence: CaseEvidence
    excluded: tuple[Source, ...]
