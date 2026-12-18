"""Time and revision policy. Keep rejected IDs and reasons out of the case payload."""

from datetime import date, timedelta
import re

from .database import Archive, grouped
from .records import (
    Delivery, DeliveryEvidence, Limit, Observation, Outcome, Request, Secondary, Source, Status,
)


def observe(report: Outcome | Secondary | None, delivery: Delivery, *,
            partial: bool = False) -> Observation:
    """A visible snapshot may still be unsettled or have an undefined value."""
    if report is None:
        return Observation(Status.UNAVAILABLE, None, "no_matching_report_at_cutoff")
    value = report.count if isinstance(report, Outcome) else report.numerator
    if value is None:
        if report.settles_on is not None:
            return Observation(Status.PENDING, report, "awaiting_published_settlement")
        return Observation(Status.UNAVAILABLE, report, "missing_observation")
    if isinstance(report, Secondary):
        if report.denominator is None or report.denominator == 0:
            return Observation(Status.UNAVAILABLE, report, "undefined_denominator")
        partial |= report.reported_on < delivery.delivery_date + timedelta(days=report.window_days)
    else:
        definition = (report.measurement_definition or "").lower()
        if "dashboard placeholder" in definition:
            return Observation(Status.UNAVAILABLE, report, "placeholder_only")
        # "Incomplete port" is an exclusion criterion for a completed phone review.
        partial |= any(token in definition for token in (
            "partial export", "final day is incomplete", "only the first six hours",
            "partial window", "incomplete window", "incomplete reporting window",
        ))
    if partial:
        return Observation(Status.PARTIAL, report, "incomplete_measurement_window")
    return Observation(Status.CONFIRMED, report, "published_observation")


class Selection:
    """One case, one cutoff. No selected versions are cached between cases."""

    def __init__(self, request: Request):
        self.request = request
        self.sources: list[Source] = []
        self.excluded: list[Source] = []

    def visible(self, table: str, key: str, published: date,
                delivery_id: str | None = None) -> bool:
        if published <= self.request.as_of:
            return True
        reason = "future_delivery" if table == "delivery_report" else "future_publication"
        self.excluded.append(Source(table, key, reason, delivery_id))
        return False

    def current_limit(self, versions: tuple[Limit, ...]) -> Limit | None:
        valid = []
        for row in versions:
            if not self.visible("ad_limits", row.limit_id, row.reported_on):
                continue
            if row.effective_on > self.request.as_of:
                self.excluded.append(Source("ad_limits", row.limit_id, "future_effective"))
                continue
            valid.append(row)
        if not valid:
            return None
        # A preliminary quote cannot displace a current signed handoff.
        def rank(row: Limit) -> tuple[bool, date, date, str]:
            preliminary = re.search(r"\b(provisional|preliminary|unsigned)\b|^next booking proposal", row.reason, re.I)
            return preliminary is None, row.effective_on, row.reported_on, row.limit_id

        best = max(valid, key=rank)
        for row in valid:
            if row != best:
                self.excluded.append(Source("ad_limits", row.limit_id, "superseded"))
        self.sources.append(Source("ad_limits", best.limit_id, "current_placement_terms"))
        return best

    def reports(self, rows: tuple[Outcome, ...] | tuple[Secondary, ...],
                delivery: Delivery, table: str) -> tuple[Observation, ...]:
        available = []
        for row in rows:
            if not self.visible(table, row.report_id, row.reported_on, row.delivery_id):
                continue
            if isinstance(row, Outcome) and row.stage == "outcome":
                definition = (row.measurement_definition or "").lower()
                signed_required = ("signed seven-day reconciliation" in self.request.question.lower()
                                   and row.event == self.request.success_event)
                # An operational export is a different cohort even with the same event label.
                if ("operational dashboard export" in definition or
                        (signed_required and "signed seven-day reconciliation" not in definition)):
                    self.excluded.append(Source(table, row.report_id, "wrong_measurement_series",
                                                row.delivery_id))
                    continue
            available.append(row)

        # A pending revision remains authoritative even after a previous numeric value.
        groups = grouped(available, lambda r: (r.stage, r.event)
                         if isinstance(r, Outcome) else ("secondary", r.metric))
        latest = []
        for key in sorted(groups):
            versions = groups[key]
            winner = max(versions, key=lambda r: (r.reported_on, r.report_id))
            latest.append(winner)
            for old in versions:
                if old != winner:
                    self.excluded.append(Source(table, old.report_id, "superseded", old.delivery_id))

        # The export window of a session denominator also bounds its paired numerator.
        partial_sessions = any(
            isinstance(row, Outcome) and "session" in row.event
            and observe(row, delivery).status == Status.PARTIAL for row in latest
        )
        result = []
        for row in latest:
            partial = partial_sessions and isinstance(row, Outcome) and "session" in row.event
            item = observe(row, delivery, partial=partial)
            result.append(item)
            self.sources.append(Source(table, row.report_id, "current_series_" + item.status,
                                       row.delivery_id))
        return tuple(result)

    def delivery_evidence(self, archive: Archive, delivery: Delivery) -> DeliveryEvidence:
        key = delivery.delivery_id
        self.sources.append(Source("delivery_report", key, "visible_delivery", key))
        outcomes = self.reports(archive.outcomes.get(key, ()), delivery, "outcome_reports")
        secondary = self.reports(archive.secondary.get(key, ()), delivery, "secondary_reports")
        qualifying = review = observe(None, delivery)
        funnel, other_outcomes, other_secondary = [], [], []
        for item in outcomes:
            if item.report.stage == "funnel":
                funnel.append(item)
            elif item.report.event == self.request.success_event:
                qualifying = item
            else:
                other_outcomes.append(item)
        for item in secondary:
            if item.report.metric == self.request.secondary_metric:
                review = item
            else:
                other_secondary.append(item)

        arms = tuple(x for x in archive.assignments.get(key, ())
                     if self.visible("ab_tests", x.comparison_id, x.reported_on, key))
        for arm in arms:
            self.sources.append(Source("ab_tests", arm.comparison_id, arm.arm_id, key))
        segments = sorted((x for x in archive.segments.get(key, ())
                           if self.visible("video_segment_metrics", x.segment_report_id,
                                           x.reported_on, key)),
                          key=lambda x: (x.segment_start_ms, x.segment_end_ms, x.segment_report_id))
        for segment in segments:
            self.sources.append(Source("video_segment_metrics", segment.segment_report_id,
                                       "original_playback_window", key))
        return DeliveryEvidence(delivery, qualifying, review, tuple(funnel), tuple(other_outcomes),
                                tuple(other_secondary), arms, tuple(segments))
