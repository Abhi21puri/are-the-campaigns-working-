"""Structural booking gates. Natural-language sign-offs remain evidence for review."""

from .records import Ad, Limit, Placement, Request, Scope


def scope_exclusions(request: Request, scope: Scope) -> tuple[str, ...]:
    reasons = []
    if scope.case_id != request.case_id:
        reasons.append("outside_request")
    if scope.eligible != 1:
        reasons.append("scope_not_authorized")
    if scope.max_spend_usd == 0:
        reasons.append("zero_scope_cap")
    return tuple(reasons)


def placement(request: Request, scope: Scope, ad: Ad, limit: Limit | None) -> Placement:
    reasons = list(scope_exclusions(request, scope))
    if ad.ad_source != "campaign":
        reasons.append("peer_only")
    if ad.campaign_id != request.campaign_id:
        reasons.append("wrong_campaign")
    if limit is not None:
        if limit.max_spend_usd == 0:
            reasons.append("zero_ad_cap")
        if limit.remaining_capacity == 0:
            reasons.append("no_remaining_capacity")
    return Placement(scope.scope_id, ad.ad_id, limit, tuple(reasons))
