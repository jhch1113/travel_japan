"""Structured Airbnb listing detail inspection models (Pydantic v2)."""

from __future__ import annotations

from datetime import date, datetime, timezone
from pydantic import BaseModel, Field

from core.models.offer import BathroomStatus


class AirbnbDetailInspection(BaseModel):
    """Detailed verification result extracted from a single Airbnb room page."""

    room_id: str
    url: str
    checkin: date
    checkout: date
    nights: int
    status: str = Field(
        default="ok",
        description="ok | paused_challenge | error | profile_not_initialized",
    )
    from_cache: bool = False
    error_message: str | None = None

    title: str = ""
    property_type_summary: str = ""
    is_entire_home: bool | None = None

    bathroom_status: BathroomStatus = BathroomStatus.UNKNOWN
    bathroom_summary: str = ""
    bathroom_evidence: list[str] = Field(default_factory=list)

    location_area: str | None = None
    nearest_station_name: str | None = None
    nearest_station_walk_min: int | None = None
    station_walk_snippets: list[str] = Field(default_factory=list)
    lat: float | None = None
    lon: float | None = None

    host_name: str | None = None
    is_superhost: bool = False
    is_guest_favorite: bool = False

    rating_5: float | None = None
    rating_10: float | None = None
    review_count: int | None = None
    review_highlights: list[str] = Field(default_factory=list)

    total_price_jpy: int | None = None
    total_price_krw: int | None = None
    per_night_jpy: int | None = None
    per_night_krw: int | None = None
    price_text: str | None = None
    previous_total_krw: int | None = None
    price_delta_krw: int | None = None

    inspected_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class AirbnbInspectionBatch(BaseModel):
    """Batch response for `inspect_airbnb_listings`."""

    checkin: date
    checkout: date
    nights: int
    adults: int
    jpy_to_krw_rate: float
    inspected_count: int = 0
    cache_hits: int = 0
    paused_challenge: bool = False
    price_changes: list[dict[str, object]] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    listings: list[AirbnbDetailInspection] = Field(default_factory=list)
