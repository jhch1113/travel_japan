"""Merged stay candidates, window quotes, dry-run estimates, and search report schemas."""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal
from pydantic import BaseModel, Field

from core.models.offer import BathroomStatus, LocationPrecision, PlatformOffer
from core.models.query import PlatformId, SearchQuery


class NearbySummary(BaseModel):
    """Spatial & transit enrichment summary (Overpass OSM + provider text)."""

    nearest_station_name: str | None = None
    nearest_station_distance_m: int | None = None
    estimated_station_walk_minutes: int | None = None
    station_count_within_800m: int = 0

    convenience_count_within_400m: int = 0
    supermarket_count_within_400m: int = 0
    nearest_convenience_or_mart_name: str | None = None
    nearest_convenience_or_mart_distance_m: int | None = None

    meets_station_criteria: bool = True
    meets_convenience_criteria: bool = True

    priority_hub_matched: bool = False
    priority_hub_access_note: str | None = None
    overpass_enriched: bool = False
    overpass_note: str | None = None


class MergedStay(BaseModel):
    """Deduplicated property across multiple platforms with side-by-side offers."""

    cluster_id: str
    canonical_name: str
    canonical_name_ja: str | None = None
    checkin: date
    checkout: date
    nights: int

    area_name: str | None = None
    lat: float | None = None
    lon: float | None = None
    location_precision: LocationPrecision = LocationPrecision.EXACT
    bathroom_status: BathroomStatus
    nearby: NearbySummary

    best_provider: PlatformId
    best_total_jpy: int
    best_total_krw: int
    best_per_night_jpy: int
    best_per_night_krw: int
    best_deeplink_url: str
    max_platform_spread_jpy: int = 0
    rating: float | None = None
    previous_best_jpy: int | None = None
    price_change_jpy: int | None = None

    offers: list[PlatformOffer] = Field(default_factory=list)


class WindowQuote(BaseModel):
    """Sliding window evaluation summary."""

    checkin: date
    checkout: date
    nights: int
    holiday_names: list[str] = Field(default_factory=list)
    weekend_or_holiday_nights: int = 0
    calendar_surge_score: float = Field(
        default=0.0,
        description="주말·공휴일 집중도 점수 (낮을수록 평일 위주 저가 구간)",
    )
    rakuten_sample_min_jpy: int | None = None
    rakuten_sample_median_jpy: int | None = None
    selected_for_deep_search: bool = False

    best_merged_total_jpy: int | None = None
    best_merged_total_krw: int | None = None
    best_stay_name: str | None = None
    best_provider: PlatformId | None = None
    candidate_count: int = 0


class DryRunEstimate(BaseModel):
    """Quota and network call projection prior to executing real API requests."""

    total_sliding_windows: int
    selected_windows_count: int
    rakuten_calls_needed: int
    rakuten_cache_hits: int
    serpapi_calls_needed: int
    serpapi_cache_hits: int
    serpapi_detail_calls_planned: int = 0
    overpass_note: str
    browser_actions_planned: int
    warnings: list[str] = Field(default_factory=list)


class PlatformDeeplink(BaseModel):
    """Filtered search URL for direct manual browsing or public_api fallback."""

    provider: PlatformId
    checkin: date
    checkout: date
    adults: int
    city: str
    url: str
    applied_filters_summary: str


class ProviderExecutionStatus(BaseModel):
    provider: str
    status: Literal["ok", "cached", "skipped", "paused_challenge", "error"]
    offers_count: int = 0
    message: str | None = None


class SearchReport(BaseModel):
    """Top-level response envelope returned by StaySearchService."""

    query: SearchQuery
    generated_at: datetime
    dry_run_estimate: DryRunEstimate | None = None
    windows: list[WindowQuote] = Field(default_factory=list)
    recommended_stays: list[MergedStay] = Field(default_factory=list)
    review_unknown_bathroom_stays: list[MergedStay] = Field(default_factory=list)
    excluded_shared_count: int = 0
    excluded_location_count: int = 0
    excluded_budget_or_rating_count: int = 0
    deeplinks: list[PlatformDeeplink] = Field(default_factory=list)
    provider_statuses: list[ProviderExecutionStatus] = Field(default_factory=list)
