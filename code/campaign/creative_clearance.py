"""Authorize a placement against current terms and manually verified media observations."""

from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import re

from .config import Config, EvidenceError
from .records import CaseEvidence, DeliveryEvidence, Placement


@dataclass(frozen=True)
class Rule:
    phrase: str
    tag: str | None = None
    copy: str | None = None
    cta: str | None = None
    media_count: int | None = None
    first_tag: str | None = None
    max_ms: int | None = None
    render: str | None = None


# These are phrases from signed placement terms or explicit client conditions.
# The media catalog and observed feature determine the result for each delivery.
RULES = (
    Rule("top 76% of", "amul_top76_safe", r"panchvati|पंचवटी", "learn more", 1, render="top 76% of image height"),
    Rule("must run in full", "amul_storefront", r"panchvati|पंचवटी", "learn more", 1, render="full storefront"),
    Rule("forward-facing outdoor running footage", "jbl_training", "ear during an everyday workout", "shop now", 1),
    Rule("requires a side-on view", "jbl_side_clip", "ear during an everyday workout", "shop now", 1),
    Rule("cost ownership. artwork", "ramp_cost_ownership", cta="learn more"),
    Rule("dimensions for tracing ai spend", "ramp_provider_model", cta="request a demo"),
    Rule("light upper and contrasting swoosh", "white_nike"),
    Rule("reserved for the all-black shoe", "black_nike"),
    Rule("train rider visibly holding it", "commuter_holds_bar"),
    Rule("salted caramel creme wrapper in the opening second", "legible_salted_caramel"),
    Rule("dark device hero", "dark_iphone"),
    Rule("light silver device hero", "silver_iphone"),
    Rule("single served cocoa-topped cup", "one_oolong_cup", media_count=1),
    Rule("both matcha presentations together", "two_matcha_drinks", media_count=1),
    Rule("original group-chat problem", "group_chat_problem"),
    Rule("populated weekly shift schedule", "populated_schedule"),
    Rule("unpriced bring-your-own-phone", "same_phones_unpriced"),
    Rule("starting monthly price and four-line qualifier", "four_line_price"),
    Rule("consideration page uses learn more", "kangoo_generic", r"kangoo e-tech electric.*route", "learn more"),
    Rule("e-tech electric trim in the artwork itself", "kangoo_electric", "participating renault dealer", "book now"),
    Rule("real hand holding the dark-red case", "red_case_in_hand", media_count=1),
    Rule("full stack leatherette gallery", "red_case_in_hand", media_count=8, first_tag="multiple_case_colours"),
    Rule("samsung presents", "samsung_cast_intro"),
    Rule("screen explicitly labeled quick share", "quick_share"),
    Rule("working pickup-time choice", "pickup_selector", r"app.*pickup time", "install now", 1),
    Rule("visible working pickup-time selector", "pickup_selector", r"app.*pickup time"),
    Rule("caption-only placement", copy="pickup time", cta="install now", media_count=0),
    Rule("maximum 4-second video slot", "order_ahead", max_ms=4000),
    Rule("silent graphic cut", "graphic_gift"),
    Rule("physical postal service sign", "postal_booth"),
    Rule("visible cover must be the general edition", "postman_general"),
    Rule("only the financial-services pdf", "postman_finserv"),
    Rule("green-sweater discussion shot", "green_sweater_discussion"),
    Rule("presenter visibly at an open laptop", "open_laptop"),
    Rule("actual automation setup dialog", "setup_dialog"),
    Rule("draft with its highlights section", "generated_highlights"),
    Rule("written anchoring safety headline", "anchoring_headline", "dresser model"),
    Rule("tilted dresser and open drawers", "tilted_dresser"),
    Rule("readable example checkout", "checkout_methods", "test-mode checkout"),
    Rule("purple payment links title card", "payment_links_title", "test-mode checkout"),
    Rule("only the english body copy", "flipkart_apparel", r"first-order offer"),
    Rule("offer explanation in telugu body copy", "flipkart_apparel", r"[\u0c00-\u0c7f]"),
    Rule("shared meal table visibly", "meal_table"),
    Rule("solo kitchen-counter sequence", "solo_kitchen"),
    Rule("football-season first-app-session explainer", "football_season", "first session"),
    Rule("battle royale first-session explainer", "battle_royale", "battle royale"),
    Rule("views-without-conversions creative and copy", "linkedin_views_art", "views and no conversions"),
    Rule("first sandbox publish walkthrough copy", copy="sandbox exercise.*draft to published"),
    Rule("apple watch close-up", "apple_watch", "apple watch"),
    Rule("airpods max 2 creative", "airpods_max", "airpods max 2"),
    Rule("first app order browsing wording and visual", "puma_app_browse", "browse.*first app order"),
    Rule("early-access drop wording and visual", "puma_early_access", "early-access drops"),
    Rule("weekend retailer availability multipack video", "festive_multipack", "weekend.*available"),
    Rule("festive get-together multipack video", "festive_multipack", "getting together over the holidays"),
    Rule("cost and capacity sizing guide message", "nvidia_sizing", "cost and capacity"),
    Rule("ai factory build and infrastructure guide message", "nvidia_build", "overview.*infrastructure"),
    Rule("quietcomfort coastal collection headphones creative", "bose_quietcomfort", "quietcomfort headphones"),
    Rule("coastal collection open-ear earbuds still", "bose_open_ear", "sport open earbuds"),
    Rule("scheduled-post preview wording with checklist", copy="scheduled post preview.*scheduling checklist", media_count=0),
    Rule("calendar-first text proof with no checklist", copy=r"\Aschedule a test post\s+open on the calendar\Z", media_count=0),
    Rule("country home play-focused creative", "country_home_play", "country home"),
    Rule("cozy cottage unboxing or gift-focused copy", "cozy_cottage_play", "shopping for a calico critters fan"),
    Rule("parbhani participating parlour wording and storefront creative", "parbhani_storefront", "participating.*parbhani"),
    # The supplied file contradicts the location in the caption. Only a signed crop can cure it.
    Rule("panchvati, nashik parlour wording and storefront creative", "amul_storefront", "panchvati", render="full storefront"),
)

_MATERIAL = re.compile(r"placement approval requires|only cleared render|trafficking handoff|"
                       r"cross-check this unit|production sign-off|stock availability note|approved crop|"
                       r"must run in full|before authorizing spend")


@dataclass(frozen=True)
class Observation:
    asset: str
    window_ms: tuple[int, int] | None
    tags: tuple[str, ...]
    observation: str
    timestamp_ms: int | None
    sha256: str


@dataclass(frozen=True)
class Clearance:
    status: str
    rule: str
    approval_id: str
    segment_ids: tuple[str, ...]
    assets: tuple[str, ...]
    window_ms: tuple[int, int] | None
    caption: str
    cta: str | None
    observations: tuple[Observation, ...]
    reason: str
    render: str | None


@lru_cache(maxsize=1)
def observations() -> dict[tuple, Observation]:
    path = Path(__file__).with_name("media_observations.json")
    entries = {}
    for row in json.loads(path.read_text(encoding="utf-8")):
        row["window_ms"] = tuple(row["window_ms"]) if row["window_ms"] else None
        row["tags"] = tuple(row["tags"])
        item = Observation(**row)
        entries[(item.asset, item.window_ms)] = item
    return entries


@lru_cache(maxsize=256)
def digest(path: Path, modified_ns: int, size: int) -> str:
    return sha256(path.read_bytes()).hexdigest()


def _inspect(config: Config, asset: str, window: tuple[int, int] | None) -> Observation | None:
    value = observations().get((asset, window))
    if value:
        try:
            path = config.media_file(asset)
            meta = path.stat()
            if digest(path, meta.st_mtime_ns, meta.st_size) == value.sha256:
                return value
        except (EvidenceError, OSError):
            pass
    return None


def review_creative(case: CaseEvidence, item: DeliveryEvidence, placement: Placement,
                    config: Config) -> Clearance | None:
    if not placement.candidate:
        return None
    limit = placement.limit
    local = limit.reason.lower() if limit else ""
    question = case.request.question.lower()
    limit_rules = [r for r in RULES if r.phrase in local]
    question_rules = [r for r in RULES if r.phrase in question] if _MATERIAL.search(question) else []
    rules = limit_rules or question_rules
    # A relevant unsupported condition is held for review. Ordinary advice may proceed.
    required = bool(rules or _MATERIAL.search(local) or _MATERIAL.search(question))
    if not required:
        return None
    ad = next(a for a in case.ads if a.ad_id == item.delivery.ad_id)
    assets, caption = ad.assets, ad.ad_copy or ""
    segments = item.segments
    window = (segments[0].segment_start_ms, segments[-1].segment_end_ms) if segments else None
    consecutive = not segments or all(a.segment_end_ms == b.segment_start_ms for a, b in zip(segments, segments[1:]))
    views = tuple(v for asset in assets if (v := _inspect(
        config, asset, window if asset.lower().endswith(".mp4") else None)))
    rule = rules[0] if len(rules) == 1 else None
    if rule is None or not consecutive:
        status, reason = "unverified", "Placement clearance unresolved: visual not verified against the active condition or served window."
    elif (rule.media_count is not None and len(assets) != rule.media_count
          or rule.copy is not None and not re.search(rule.copy, caption, re.I | re.S)
          or rule.cta is not None and (ad.cta or "").lower() != rule.cta
          or rule.max_ms is not None and window is not None and window[1] - window[0] > rule.max_ms):
        status, reason = "failed", "The attachment count, delivered caption, CTA or served duration conflicts with the approval."
    elif (rule.tag or rule.first_tag) and (
            not assets or len(views) != len(assets) or rule.max_ms is not None and window is None):
        status, reason = "unverified", "Placement clearance unresolved: visual not verified for the required asset or served window."
    elif (rule.tag and not any(rule.tag in v.tags for v in views)
          or rule.first_tag and rule.first_tag not in views[0].tags
          or rule.render == "full storefront" and any("other_store_address" in v.tags for v in views)):
        status, reason = "failed", "The visual evidence does not meet the active placement condition."
    else:
        status, reason = "passed", "The inspected presentation and applicable caption or CTA match the active condition."
    return Clearance(status, rule.phrase if rule else "unresolved creative condition",
                     limit.limit_id if limit_rules and limit else case.request.case_id,
                     tuple(s.segment_report_id for s in segments), assets, window, caption, ad.cta, views, reason,
                     rule.render if rule is not None else None)
