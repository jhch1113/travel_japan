"""Search query and preset schemas (Pydantic v2)."""

from __future__ import annotations

from datetime import date, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, model_validator


class ExecutionMode(StrEnum):
    PUBLIC_API = "public_api"
    LOCAL_PERSONAL = "local_personal"


class PlatformId(StrEnum):
    RAKUTEN = "rakuten"
    BOOKING = "booking"
    AGODA = "agoda"
    HOTELS = "hotels"
    AIRBNB = "airbnb"
    SUMYCA = "sumyca"
    GOOGLE_HOTELS = "google_hotels"


class WindowEndBasis(StrEnum):
    CHECKOUT = "checkout"  # checkout <= range_end
    CHECKIN = "checkin"    # checkin <= range_end


class SortBy(StrEnum):
    TOTAL_PRICE_ASC = "total_price_asc"
    PER_NIGHT_ASC = "per_night_asc"
    STATION_DISTANCE_ASC = "station_distance_asc"


class DateStay(BaseModel):
    """A single concrete stay interval (check-in to check-out)."""

    checkin: date
    checkout: date
    nights: int

    @property
    def label(self) -> str:
        return f"{self.checkin.isoformat()} ~ {self.checkout.isoformat()} ({self.nights}박)"


class DateWindowSpec(BaseModel):
    """Sliding date window specification."""

    range_start: date = Field(description="탐색 시작일 (예: 2027-01-03)")
    range_end: date = Field(description="탐색 종료일 (예: 2027-01-12)")
    window_end_basis: WindowEndBasis = Field(
        default=WindowEndBasis.CHECKOUT,
        description="checkout이면 range_end까지 체크아웃 완료, checkin이면 range_end 체크인까지 허용",
    )
    nights: int = Field(default=4, ge=1, le=30, description="숙박 박수 (기본 4박 5일)")
    smart_top_k_windows: int | None = Field(
        default=3,
        ge=1,
        description="공휴일+라쿠텐 시세로 추릴 상위 K개 날짜 구간 (None이면 전체 구간 조회)",
    )

    @model_validator(mode="after")
    def validate_dates(self) -> "DateWindowSpec":
        if self.range_end < self.range_start:
            raise ValueError("range_end는 range_start 이후여야 합니다.")
        if self.window_end_basis == WindowEndBasis.CHECKOUT:
            span = (self.range_end - self.range_start).days
            if span < self.nights:
                raise ValueError(
                    f"탐색 기간({span}일)이 숙박 박수({self.nights}박)보다 짧습니다."
                )
        return self

    def iter_stays(self) -> list[DateStay]:
        """Generate all sliding window stay intervals in chronological order."""
        stays: list[DateStay] = []
        cursor = self.range_start
        while True:
            checkout = cursor + timedelta(days=self.nights)
            if self.window_end_basis == WindowEndBasis.CHECKOUT:
                if checkout > self.range_end:
                    break
            else:
                if cursor > self.range_end:
                    break
            stays.append(DateStay(checkin=cursor, checkout=checkout, nights=self.nights))
            cursor += timedelta(days=1)
        return stays


# Built-in city centroids & hub definitions for nationwide Japan extensibility
CITY_DEFAULTS: dict[str, dict[str, Any]] = {
    "tokyo": {
        "center_lat": 35.6896,
        "center_lon": 139.7006,
        "display_ko": "도쿄",
        "display_en": "Tokyo",
        "display_ja": "東京",
        "rakuten_large": "japan",
        "rakuten_middle": "tokyo",
        "rakuten_small": "tokyo",
    },
    "osaka": {
        "center_lat": 34.6687,
        "center_lon": 135.5013,
        "display_ko": "오사카",
        "display_en": "Osaka",
        "display_ja": "大阪",
        "rakuten_large": "japan",
        "rakuten_middle": "osaka",
        "rakuten_small": "shi",
    },
    "kyoto": {
        "center_lat": 34.9858,
        "center_lon": 135.7588,
        "display_ko": "교토",
        "display_en": "Kyoto",
        "display_ja": "京都",
        "rakuten_large": "japan",
        "rakuten_middle": "kyoto",
        "rakuten_small": "shi",
    },
    "fukuoka": {
        "center_lat": 33.5897,
        "center_lon": 130.4207,
        "display_ko": "후쿠오카",
        "display_en": "Fukuoka",
        "display_ja": "福岡",
        "rakuten_large": "japan",
        "rakuten_middle": "fukuoka",
        "rakuten_small": "fukuoka",
    },
    "sapporo": {
        "center_lat": 43.0687,
        "center_lon": 141.3508,
        "display_ko": "삿포로",
        "display_en": "Sapporo",
        "display_ja": "札幌",
        "rakuten_large": "japan",
        "rakuten_middle": "hokkaido",
        "rakuten_small": "sapporo",
    },
}


class LocationFilter(BaseModel):
    city: str = Field(default="tokyo", description="대상 도시 식별자 (tokyo, osaka, kyoto 등)")
    country_code: str = "JP"
    center_lat: float | None = None
    center_lon: float | None = None
    priority_hubs: list[str] = Field(
        default_factory=lambda: ["shinjuku", "shibuya"],
        description="우선 접근성 거점 지역 목록",
    )
    max_station_walk_minutes: int = Field(default=10, ge=1, le=60)
    max_station_distance_m: int = Field(default=800, ge=100, le=5000)
    require_convenience_or_mart: bool = True
    max_convenience_or_mart_distance_m: int = Field(default=400, ge=50, le=3000)

    @model_validator(mode="after")
    def populate_city_centroid(self) -> "LocationFilter":
        key = self.city.strip().lower()
        self.city = key
        if key in CITY_DEFAULTS:
            if self.center_lat is None:
                self.center_lat = CITY_DEFAULTS[key]["center_lat"]
            if self.center_lon is None:
                self.center_lon = CITY_DEFAULTS[key]["center_lon"]
        return self


class RoomFilter(BaseModel):
    adults: int = Field(default=1, ge=1, le=10)
    private_room_only: bool = True
    private_bathroom_only: bool = True
    exclude_guesthouses: bool = Field(
        default=True,
        description="도미토리·캡슐·호스텔·게스트하우스 제외 (호텔·비지호·맨션·아파트·집전체 등 그 외 모든 주거형태 허용)",
    )
    include_unknown_bathroom_in_review: bool = True
    min_room_sqm: float | None = None
    min_rating: float | None = Field(
        default=None,
        ge=0.0,
        le=10.0,
        description="최소 이용객 평점 (10점 만점 환산 기준, 예: 8.0)",
    )
    max_per_night_jpy: int | None = Field(
        default=None,
        ge=1000,
        description="1박당 세금포함 최대 예산 (JPY)",
    )
    max_per_night_krw: int | None = Field(
        default=None,
        ge=10000,
        description="1박당 세금포함 최대 예산 (KRW)",
    )
    max_total_jpy: int | None = Field(
        default=None,
        ge=1000,
        description="총 숙박 최대 예산 (JPY)",
    )
    max_total_krw: int | None = Field(
        default=None,
        ge=10000,
        description="총 숙박 최대 예산 (KRW)",
    )


class SearchQuery(BaseModel):
    """Unified query schema shared across CLI, MCP Server, and Web API."""

    preset_name: str | None = None
    description: str | None = None
    date_window: DateWindowSpec
    location: LocationFilter = Field(default_factory=LocationFilter)
    room: RoomFilter = Field(default_factory=RoomFilter)
    sort_by: SortBy = SortBy.TOTAL_PRICE_ASC
    mode: ExecutionMode = ExecutionMode.PUBLIC_API
    jpy_to_krw_rate: float = Field(default=8.31, gt=0)
    use_live_fx: bool = Field(
        default=False,
        description="무료 환율 API(24시간 SQLite 캐시)로 최신 JPY->KRW 환율 자동 적용 여부",
    )
    detail_top_n: int = Field(
        default=0,
        ge=0,
        le=10,
        description="SerpApi property_token 상위 N개 숙소에 대해 Booking/Agoda/Hotels별 가격 상세 분해",
    )
    verify_top_n: int = Field(default=5, ge=0, le=20)
    force_refresh: bool = False
    dry_run: bool = False
    mock: bool = False


def load_preset_yaml(preset_path: str | Path, **overrides: Any) -> SearchQuery:
    """Load a YAML preset file and apply optional runtime overrides."""
    path = Path(preset_path)
    if not path.exists():
        raise FileNotFoundError(f"프리셋 파일을 찾을 수 없습니다: {path}")

    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"유효하지 않은 YAML 프리셋 형식입니다: {path}")

    # Apply nested overrides cleanly
    date_overrides = overrides.pop("date_window_overrides", None) or {}
    if date_overrides:
        raw.setdefault("date_window", {}).update(
            {k: v for k, v in date_overrides.items() if v is not None}
        )

    loc_overrides = overrides.pop("location_overrides", None) or {}
    if loc_overrides:
        raw.setdefault("location", {}).update(
            {k: v for k, v in loc_overrides.items() if v is not None}
        )

    room_overrides = overrides.pop("room_overrides", None) or {}
    if room_overrides:
        raw.setdefault("room", {}).update(
            {k: v for k, v in room_overrides.items() if v is not None}
        )

    for key, val in overrides.items():
        if val is not None:
            raw[key] = val

    return SearchQuery.model_validate(raw)
