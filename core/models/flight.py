"""Flight search and combined Flight+Stay trip comparison models (Pydantic v2)."""

from __future__ import annotations

from datetime import date, datetime, timezone
from pydantic import BaseModel, Field


class FlightDeeplink(BaseModel):
    """Pre-filtered flight search deeplink for a specific flight meta-search platform."""

    platform: str
    platform_label: str
    outbound_date: date
    return_date: date
    origin: str
    destination: str
    url: str
    filter_summary: str


class FlightLeg(BaseModel):
    """A single flight segment."""

    departure_airport_id: str
    departure_airport_name: str = ""
    departure_time: str = ""
    arrival_airport_id: str
    arrival_airport_name: str = ""
    arrival_time: str = ""
    airline: str = ""
    flight_number: str = ""
    duration_min: int | None = None


class FlightOffer(BaseModel):
    """A normalized round-trip flight itinerary from Google Flights (SerpApi)."""

    outbound_date: date
    return_date: date
    origin: str
    destination: str
    price_krw: int
    price_jpy: int
    airlines: list[str] = Field(default_factory=list)
    stops: int = 0
    total_duration_min: int | None = None
    is_best_flight: bool = False
    legs: list[FlightLeg] = Field(default_factory=list)
    extensions: list[str] = Field(default_factory=list)
    booking_url: str | None = None
    from_cache: bool = False
    ticketing_type: str = "google_roundtrip"
    deep_search: bool = False
    departure_token: str | None = None


class FlightPriceInsights(BaseModel):
    """Google Flights price level telemetry when available."""

    lowest_price_krw: int | None = None
    price_level: str | None = None  # "low" | "typical" | "high"
    typical_low_krw: int | None = None
    typical_high_krw: int | None = None


class FlightWindowResult(BaseModel):
    """Flight search result for one specific outbound/return date pair."""

    outbound_date: date
    return_date: date
    nights: int
    origin: str
    destination: str
    status: str = "ok"  # ok | skipped | dry_run | error
    from_cache: bool = False
    error_message: str | None = None
    lowest_price_krw: int | None = None
    lowest_price_jpy: int | None = None
    cheapest_offer: FlightOffer | None = None
    offers: list[FlightOffer] = Field(default_factory=list)
    price_insights: FlightPriceInsights | None = None
    deeplinks: list[FlightDeeplink] = Field(default_factory=list)


class FlightSearchReport(BaseModel):
    """Report returned by `search_flights` across 1 or more date windows."""

    city: str
    origin: str
    destination: str
    adults: int
    nonstop_only: bool
    jpy_to_krw_rate: float
    dry_run: bool = False
    serpapi_calls_planned: int = 0
    serpapi_cache_hits: int = 0
    serpapi_calls_made: int = 0
    windows: list[FlightWindowResult] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    generated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class TripWindowSummary(BaseModel):
    """Combined Flight (round-trip) + Stay (N nights) comparison for a single date window."""

    checkin: date
    checkout: date
    nights: int
    holiday_names: list[str] = Field(default_factory=list)
    weekend_or_holiday_nights: int = 0
    calendar_surge_score: float = 0.0

    # Cheapest flight summary
    flight_price_krw: int | None = None
    flight_price_jpy: int | None = None
    flight_airline: str | None = None
    flight_stops: int | None = None
    flight_duration_min: int | None = None
    flight_price_level: str | None = None
    flight_airport: str | None = None
    airport_transit_rt_krw: int | None = None
    airport_transit_min: int | None = None
    airport_transit_route: str | None = None
    true_trip_total_krw: int | None = None

    # Cheapest qualifying stay summary
    stay_name: str | None = None
    stay_platform: str | None = None
    stay_bathroom_status: str | None = None
    stay_rating: float | None = None
    stay_total_krw: int | None = None
    stay_total_jpy: int | None = None
    stay_per_night_krw: int | None = None
    stay_count_confirmed: int = 0
    stay_count_unknown: int = 0

    # Combined total (Flight + Stay)
    combined_total_krw: int | None = None
    combined_total_jpy: int | None = None
    delta_from_cheapest_krw: int | None = None

    flight_deeplinks: list[FlightDeeplink] = Field(default_factory=list)
    stay_deeplink_urls: dict[str, str] = Field(default_factory=dict)


class TripComparisonReport(BaseModel):
    """Combined Flight + Stay sliding window optimizer report (`compare_trip_windows`)."""

    city: str
    origin: str
    destination: str
    range_start: date
    range_end: date
    nights: int
    adults: int
    nonstop_only: bool
    jpy_to_krw_rate: float
    dry_run: bool = False

    # Transparent quota accounting
    total_windows: int = 0
    flight_serpapi_calls_needed: int = 0
    flight_cache_hits: int = 0
    hotel_serpapi_calls_needed: int = 0
    hotel_cache_hits: int = 0
    total_serpapi_calls_needed: int = 0
    serpapi_calls_made: int = 0

    best_window_label: str | None = None
    windows: list[TripWindowSummary] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    generated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class CompactOneWayLeg(BaseModel):
    """Minimal token-efficient snapshot of a single one-way flight option."""

    flight_date: date
    airline: str
    flight_number: str | None = None
    dep_airport: str
    arr_airport: str
    dep_time: str  # HH:MM (or YYYY-MM-DD HH:MM)
    arr_time: str
    duration_min: int | None = None
    stops: int = 0
    price_krw: int
    price_jpy: int


class FlightMatrixDaySnapshot(BaseModel):
    """Cached one-way offers for a single date & direction (outbound or return)."""

    flight_date: date
    direction: str  # "outbound" | "return"
    origin: str
    destination: str
    time_window: str | None = None
    status: str = "ok"  # ok | cached | dry_run | empty | skipped | error
    error_message: str | None = None
    lowest_price_krw: int | None = None
    previous_lowest_krw: int | None = None
    price_delta_krw: int | None = None
    offers: list[CompactOneWayLeg] = Field(default_factory=list)
    fetched_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class FlightMatrixPair(BaseModel):
    """Locally computed outbound + return combination from cached one-way matrix."""

    outbound_date: date
    return_date: date
    nights: int
    total_price_krw: int
    total_price_jpy: int
    same_airline: bool
    outbound: CompactOneWayLeg
    inbound: CompactOneWayLeg
    price_delta_krw: int | None = None
    delta_from_cheapest_krw: int = 0


class UnifiedFlightFare(BaseModel):
    """Normalized flight fare across ticketing types and booking sites."""

    outbound_date: date
    return_date: date
    nights: int
    ticketing_type: str  # "oneway_split_same" | "oneway_split_cross" | "google_roundtrip" | "naver_roundtrip"
    source_site: str  # "google_flights" | "naver_flights"
    payment_condition: str = "unconditional"  # "unconditional" | "card_discount"
    payment_note: str | None = None
    baggage_note: str | None = None
    total_price_krw: int
    total_price_jpy: int
    airlines: list[str] = Field(default_factory=list)
    outbound_summary: str = ""
    return_summary: str | None = None
    return_detail_level: str = "exact"  # "exact" | "server_filtered"
    stops: int = 0
    booking_url: str | None = None
    from_cache: bool = False
    delta_from_cheapest_krw: int = 0
    arrival_airport: str | None = None
    return_airport: str | None = None
    transit_rt_krw: int = 0
    transit_min_oneway: int | None = None
    transit_route: str | None = None
    baggage_addon_krw: int = 0
    fx_fee_krw: int = 0
    effective_total_krw: int | None = None
    risk_tag: str | None = None  # "self_transfer" | "separate_tickets" | None
    inferred_return_hint: str | None = None


class FlightMatrixSnapshot(BaseModel):
    """Persisted one-way split flight matrix JSON (`O(M+N)` calls covering all `M×N` combos)."""

    matrix_id: str
    city: str
    origin: str
    destination: str
    range_start: date
    range_end: date
    min_nights: int
    max_nights: int | None = None
    adults: int = 1
    nonstop_only: bool = True
    deep_search: bool = False
    outbound_times: str | None = None
    return_times: str | None = None
    jpy_to_krw_rate: float
    dry_run: bool = False
    serpapi_calls_planned: int = 0
    serpapi_cache_hits: int = 0
    serpapi_calls_made: int = 0
    verified_roundtrip_windows: int = 0
    total_possible_windows: int = 0
    json_path: str | None = None
    outbound_days: dict[str, FlightMatrixDaySnapshot] = Field(default_factory=dict)
    return_days: dict[str, FlightMatrixDaySnapshot] = Field(default_factory=dict)
    roundtrip_fares: dict[str, list[UnifiedFlightFare]] = Field(default_factory=dict)
    price_changes: list[dict[str, object]] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
