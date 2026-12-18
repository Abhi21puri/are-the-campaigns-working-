"""Reusable evidence API. No predictions, model calls, or CSV output."""

from functools import lru_cache
import re

from .config import Config, EvidenceError, MissingBrief
from .database import Archive
from .eligibility import placement, scope_exclusions
from .inputs import current_shared_cap, load_briefs, load_requests
from .records import Ad, CaseEvidence, Delivery, Request, Retrieval, Source, Status
from .temporal import Selection


class EvidenceEngine:
    def __init__(self, config: Config | None = None):
        self.config = config or Config()
        root = self.config.dataset
        self.scored = load_requests(root / "marketing_requests.csv")
        self.samples = load_requests(root / "sample_marketing_requests.csv")
        if self.scored.keys() & self.samples.keys():
            raise EvidenceError("Scored and sample case IDs overlap")
        self.briefs = load_briefs(self.config)
        self.archive = Archive(self.config)

    def _peer_records(self, request: Request) -> tuple[tuple[Ad, ...], tuple[Delivery, ...]]:
        """Only detached peer scopes from this campaign may cross the case boundary."""
        question = request.question.casefold()
        references = set(re.findall(r"\bdelivery_\d+\b", question))
        ad_ids = set(re.findall(r"\bad_\d+\b", question))
        ads, deliveries = [], []
        for ad in self.archive.peers.get(request.campaign_id, ()):
            detached = self.archive.detached.get(ad.ad_id, ())
            if (ad.brand.casefold() in question or ad.ad_id in ad_ids
                    or any(d.delivery_id in references for d in detached)):
                ads.append(ad)
                deliveries.extend(detached)
        return tuple(ads), tuple(deliveries)

    def get_case_evidence(self, case_id: str) -> CaseEvidence:
        return self.retrieve(case_id).evidence

    def retrieve(self, case_id: str) -> Retrieval:
        """Return evidence plus a separate audit trail containing no excluded values."""
        request = self.scored.get(case_id) or self.samples.get(case_id)
        if request is None:
            raise EvidenceError(f"Unknown case ID: {case_id}")
        brief = self.briefs.get(request.campaign_id)
        if brief is None:
            raise MissingBrief(f"No brief for {request.campaign_id}")
        archive = self.archive
        selection = Selection(request)
        selection.sources.extend((
            Source("requests", case_id, "request_terms"),
            Source("campaign_briefs", brief.campaign_id, brief.path),
        ))
        warnings = []
        scopes = archive.by_case.get(case_id, ())
        if not scopes:
            raise EvidenceError(f"{case_id}: missing scopes")
        eligible, excluded, client_rows = [], [], []
        for scope in scopes:
            reasons = scope_exclusions(request, scope)
            (excluded if reasons else eligible).append(scope)
            selection.sources.append(Source("case_scopes", scope.scope_id,
                                            ", ".join(reasons) or "eligible_scope"))
            visible = [d for d in archive.by_scope.get(scope.scope_id, ())
                       if selection.visible("delivery_report", d.delivery_id, d.delivery_date)]
            if not visible:
                warnings.append(f"{scope.scope_id}: no visible deliveries")
            if not reasons and not visible:
                warnings.append(f"{scope.scope_id}: cannot substantiate an eligible booking")
            client_rows.extend(visible)

        peer_ads, detached = self._peer_records(request)
        ads = {ad.ad_id: ad for ad in peer_ads}
        peer_rows = [d for d in detached if selection.visible(
            "delivery_report", d.delivery_id, d.delivery_date)]
        peer_scopes = tuple(archive.scopes[key] for key in sorted({d.scope_id for d in peer_rows}))
        for scope in peer_scopes:
            selection.sources.append(Source("case_scopes", scope.scope_id, "peer_only"))

        placements = {}
        clients = []
        for row in sorted(client_rows, key=lambda d: d.delivery_id):
            ad = archive.ads.get(row.ad_id)
            if ad is None or ad.campaign_id != request.campaign_id:
                raise EvidenceError(f"{row.delivery_id}: missing or mismatched ad")
            ads[row.ad_id] = ad
            pair = (row.scope_id, row.ad_id)
            if pair not in placements:
                limit = selection.current_limit(archive.limits.get(pair, ()))
                placements[pair] = placement(request, archive.scopes[row.scope_id], ad, limit)
            evidence = selection.delivery_evidence(archive, row)
            clients.append(evidence)
            for name, fact in (("qualifying", evidence.qualifying), ("secondary", evidence.secondary)):
                if fact.status != Status.CONFIRMED:
                    warnings.append(f"{row.delivery_id}: {name} {fact.status} ({fact.reason})")
            if any(item.status == Status.PARTIAL for item in evidence.funnel):
                warnings.append(f"{row.delivery_id}: partial funnel measurement window")
            for item in evidence.funnel:
                if item.status == Status.UNAVAILABLE:
                    warnings.append(f"{row.delivery_id}: {item.report.report_id} {item.reason}")

        peers = tuple(selection.delivery_evidence(archive, row)
                      for row in sorted(peer_rows, key=lambda d: d.delivery_id))
        catalog = tuple(ads[key] for key in sorted(ads))
        for ad in catalog:
            selection.sources.append(Source("ads", ad.ad_id, ad.ad_source))
            for path in ad.assets:
                if path in archive.asset_errors:
                    warnings.append(f"{ad.ad_id}: unresolved media reference")
        cap = current_shared_cap(request)
        if cap:
            selection.sources.append(Source("requests", case_id, "current_shared_cap"))
        elif "shared cap" in request.question.casefold():
            warnings.append(f"{case_id}: unresolved shared spending terms")
        result = CaseEvidence(
            request=request, split="scored" if case_id in self.scored else "sample",
            brief=brief, shared_cap=cap, ads=catalog,
            eligible_scopes=tuple(eligible), excluded_scopes=tuple(excluded),
            placements=tuple(placements[key] for key in sorted(placements)),
            deliveries=tuple(clients), peer_scopes=peer_scopes, peer_deliveries=peers,
            sources=tuple(selection.sources), warnings=tuple(warnings),
        )
        return Retrieval(result, tuple(selection.excluded))


@lru_cache(maxsize=1)
def _default_engine() -> EvidenceEngine:
    return EvidenceEngine()


def get_case_evidence(case_id: str) -> CaseEvidence:
    """Convenience API for repeated requests against the default release."""
    return _default_engine().get_case_evidence(case_id)
