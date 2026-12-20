"""Normalized platform offer and price breakdown schemas."""

from __future__ import annotations

from datetime import date, datetime
from enum import StrEnum
from pydantic import BaseModel, Field

from core.models.query import PlatformId


class BathroomStatus(StrEnum):
    CONFIRMED_PRIVATE = "confirmed_private"
    UNKNOWN = "unknown"
    SHARED_EXCLUDED = "shared_excluded"


class LocationPrecision(StrEnum):
    EXACT = "exact"
    APPROXIMATE = "approximate"


class LoginContext(StrEnum):
    PUBLIC_API = "public_api"
    PERSONAL_BROWSER_SEARCH = "personal_browser_search"
    PERSONAL_BROWSER_VERIFIED = "personal_browser_verified"
    MOCK = "mock"


class PriceBreakdown(BaseModel):
    """Transparent price representation with JPY + KRW and fee/tax basis."""

    currency: str = "JPY"
    total_price_jpy: int = Field(ge=0, description="세금·봉사료·청소비 반영 총 숙박 요금 (JPY)")
    per_night_jpy: int = Field(ge=0, description="1박 환산 요금 (JPY)")
    total_price_krw: int = Field(ge=0, description="설정 환율 기준 총 숙박 요금 (KRW)")
    per_night_krw: int = Field(ge=0, description="설정 환율 기준 1박 요금 (KRW)")
    exchange_rate_jpy_to_krw: float = Field(gt=0)
    taxes_and_fees_included: bool = True
    cleaning_fee_jpy: int | None = None
    onsite_accommodation_tax_est_jpy: int = Field(
        default=0,
        ge=0,
        description="지자체(도쿄도 등) 현장 납부 예상 숙박세 별도 안내 금액 (JPY)",
    )
    price_basis_label: str
    original_public_total_jpy: int | None = Field(
        default=None,
        description="로그인 검증 전 1차 비로그인 총액 (JPY)",
    )
    member_discount_jpy: int = Field(
        default=0,
        description="내 계정 로그인 재확인으로 추가 절약된 금액 (JPY)",
    )


class PlatformOffer(BaseModel):
    """Normalized stay offer from a single platform."""

    provider: PlatformId
    external_id: str
    checkin: date
    checkout: date
    nights: int

    raw_name: str
    name_ja: str | None = None
    normalized_name_key: str

    room_type_text: str = ""
    plan_description: str = ""
    amenities: list[str] = Field(default_factory=list)
    room_sqm: float | None = None

    is_private_room: bool
    bathroom_status: BathroomStatus
    classification_evidence: list[str] = Field(default_factory=list)

    area_name: str | None = None
    lat: float | None = None
    lon: float | None = None
    location_precision: LocationPrecision = LocationPrecision.EXACT

    station_walk_text: str | None = None
    parsed_station_walk_minutes: int | None = None
    parsed_station_name: str | None = None

    rating: float | None = None
    review_count: int | None = None

    price: PriceBreakdown
    login_context: LoginContext
    deeplink_url: str
    property_token: str | None = None
    fetched_at: datetime
    from_cache: bool = False
