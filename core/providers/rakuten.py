"""Rakuten Travel Official API adapter (VacantHotelSearch & HotelDetailSearch).

Supports both classic `app.rakuten.co.jp` (`RAKUTEN_APP_ID`) and newer
`openapi.rakuten.co.jp` (`RAKUTEN_APP_ID` + `RAKUTEN_ACCESS_KEY`) endpoints,
normalizing per-person (`chargeFlag=0`) vs per-room (`chargeFlag=1`) charges
into full-stay room totals in JPY.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import httpx

from core.cache.sqlite_cache import SQLiteCache, make_cache_key
from core.classifiers.room_bath import classify_room_and_bathroom
from core.config import AppSettings
from core.enrichers.transit import parse_station_walk_text
from core.models.offer import LocationPrecision, LoginContext, PlatformOffer
from core.models.query import CITY_DEFAULTS, DateStay, PlatformId, SearchQuery
from core.pipeline.dedup import normalize_stay_name
from core.pricing.currency import build_price_breakdown
from core.providers.base import BaseProvider


CLASSIC_VACANT_URL = (
    "https://app.rakuten.co.jp/services/api/Travel/VacantHotelSearch/20170426"
)
OPENAPI_VACANT_URL = (
    "https://openapi.rakuten.co.jp/engine/api/Travel/VacantHotelSearch/20170426"
)
CLASSIC_DETAIL_URL = (
    "https://app.rakuten.co.jp/services/api/Travel/HotelDetailSearch/20170426"
)
OPENAPI_DETAIL_URL = (
    "https://openapi.rakuten.co.jp/engine/api/Travel/HotelDetailSearch/20170426"
)


class RakutenProvider(BaseProvider):
    """Official Rakuten Travel VacantHotelSearch / HotelDetailSearch provider."""

    provider_id = PlatformId.RAKUTEN

    def __init__(
        self,
        settings: AppSettings,
        cache: SQLiteCache,
        http_client: httpx.AsyncClient | None = None,
        search_radius_km: float = 3.0,
        max_pages: int = 1,
    ) -> None:
        self.settings = settings
        self.cache = cache
        self._client = http_client
        self.search_radius_km = search_radius_km
        self.max_pages = max_pages

    @property
    def vacant_endpoint(self) -> str:
        return (
            OPENAPI_VACANT_URL
            if self.settings.get_rakuten_access_key()
            else CLASSIC_VACANT_URL
        )

    @property
    def detail_endpoint(self) -> str:
        return (
            OPENAPI_DETAIL_URL
            if self.settings.get_rakuten_access_key()
            else CLASSIC_DETAIL_URL
        )

    def _build_query_params(
        self, query: SearchQuery, stay: DateStay, page: int = 1
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "format": "json",
            "formatVersion": 2,
            "checkinDate": stay.checkin.isoformat(),
            "checkoutDate": stay.checkout.isoformat(),
            "adultNum": query.room.adults,
            "roomNum": 1,
            "hits": 30,
            "page": page,
            "datumType": 1,  # WGS84 decimal degrees
            "sort": "+roomCharge",
        }
        app_id = self.settings.get_rakuten_app_id()
        if app_id:
            params["applicationId"] = app_id
        access_key = self.settings.get_rakuten_access_key()
        if access_key:
            params["accessKey"] = access_key
        if self.settings.rakuten_affiliate_id:
            params["affiliateId"] = self.settings.rakuten_affiliate_id

        # Prefer WGS84 coordinate search around target center when available; otherwise class codes
        if query.location.center_lat is not None and query.location.center_lon is not None:
            params["latitude"] = round(query.location.center_lat, 5)
            params["longitude"] = round(query.location.center_lon, 5)
            params["searchRadius"] = self.search_radius_km
        else:
            city_meta = CITY_DEFAULTS.get(query.location.city.lower())
            if city_meta:
                params["largeClassCode"] = city_meta["rakuten_large"]
                params["middleClassCode"] = city_meta["rakuten_middle"]
                params["smallClassCode"] = city_meta["rakuten_small"]
            else:
                params["keyword"] = query.location.city

        return params

    def cache_key_for(self, query: SearchQuery, stay: DateStay, page: int = 1) -> str:
        params = self._build_query_params(query, stay, page=page)
        return make_cache_key("rakuten_vacant_v1", params)

    async def search(
        self,
        query: SearchQuery,
        stay: DateStay,
    ) -> list[PlatformOffer]:
        if not self.settings.has_rakuten_key:
            return []

        offers: list[PlatformOffer] = []
        owns_client = self._client is None
        client = self._client or httpx.AsyncClient(timeout=15.0)

        try:
            for page in range(1, self.max_pages + 1):
                cache_key = self.cache_key_for(query, stay, page=page)
                cached_payload = (
                    None if query.force_refresh else self.cache.get(cache_key)
                )
                from_cache = cached_payload is not None

                if cached_payload is None:
                    params = self._build_query_params(query, stay, page=page)
                    resp = await client.get(self.vacant_endpoint, params=params)
                    if resp.status_code == 404:
                        # Rakuten Travel API returns HTTP 404 JSON when 0 vacant hotels match
                        break
                    resp.raise_for_status()
                    cached_payload = resp.json()
                    if isinstance(cached_payload, dict) and cached_payload.get("error"):
                        err_desc = cached_payload.get("error_description") or cached_payload.get("error")
                        raise RuntimeError(f"Rakuten Travel API error: {err_desc}")
                    self.cache.set(
                        cache_key,
                        "rakuten_vacant_v1",
                        cached_payload,
                        ttl_seconds=self.settings.cache_ttl_seconds,
                    )

                raw_hotels = cached_payload.get("hotels", [])
                if not raw_hotels:
                    break

                for raw_hotel in raw_hotels:
                    normalized = self.normalize(
                        {"hotel_entry": raw_hotel, "_from_cache": from_cache},
                        query,
                        stay,
                    )
                    offers.extend(normalized)

                page_count = int(
                    cached_payload.get("pagingInfo", {}).get("pageCount", 1)
                )
                if page >= page_count:
                    break
        finally:
            if owns_client:
                await client.aclose()

        return offers

    async def fetch_hotel_detail(
        self, hotel_no: int | str, *, force_refresh: bool = False
    ) -> dict[str, Any] | None:
        """Fetch HotelDetailSearch metadata (bathroom/room facilities) with 30-day SQLite caching."""
        app_id = self.settings.get_rakuten_app_id()
        if not app_id:
            return None

        params: dict[str, Any] = {
            "format": "json",
            "formatVersion": 2,
            "hotelNo": hotel_no,
            "datumType": 1,
            "responseType": "large",
            "applicationId": app_id,
        }
        access_key = self.settings.get_rakuten_access_key()
        if access_key:
            params["accessKey"] = access_key

        cache_key = make_cache_key("rakuten_detail_v1", params)
        if not force_refresh:
            cached = self.cache.get(cache_key)
            if cached is not None:
                return cached

        owns_client = self._client is None
        client = self._client or httpx.AsyncClient(timeout=15.0)
        try:
            resp = await client.get(self.detail_endpoint, params=params)
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            payload = resp.json()
            self.cache.set(
                cache_key,
                "rakuten_detail_v1",
                payload,
                ttl_seconds=self.settings.overpass_ttl_seconds,
            )
            return payload
        finally:
            if owns_client:
                await client.aclose()

    def normalize(
        self,
        raw_item: dict[str, Any],
        query: SearchQuery,
        stay: DateStay,
    ) -> list[PlatformOffer]:
        """Normalize Rakuten VacantHotelSearch (formatVersion 1 or 2) into PlatformOffer objects."""
        entry = raw_item.get("hotel_entry", raw_item)
        from_cache = bool(raw_item.get("_from_cache", False))
        now = datetime.now(timezone.utc)

        # Unify formatVersion=2 (list of dicts) and formatVersion=1 ({"hotel": [dicts...]})
        blocks: list[dict[str, Any]]
        if isinstance(entry, list):
            blocks = [b for b in entry if isinstance(b, dict)]
        elif isinstance(entry, dict) and isinstance(entry.get("hotel"), list):
            blocks = [b for b in entry["hotel"] if isinstance(b, dict)]
        elif isinstance(entry, dict):
            blocks = [entry]
        else:
            return []

        basic_info: dict[str, Any] = {}
        room_entries: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []

        for block in blocks:
            if "hotelBasicInfo" in block and isinstance(block["hotelBasicInfo"], dict):
                basic_info.update(block["hotelBasicInfo"])
            elif "hotelNo" in block and "hotelName" in block:
                basic_info.update(block)

            if "roomInfo" in block and isinstance(block["roomInfo"], list):
                current_room_basic: dict[str, Any] | None = None
                current_charges: list[dict[str, Any]] = []
                for r_sub in block["roomInfo"]:
                    if not isinstance(r_sub, dict):
                        continue
                    if "roomBasicInfo" in r_sub and isinstance(r_sub["roomBasicInfo"], dict):
                        if current_room_basic is not None and current_charges:
                            room_entries.append((current_room_basic, current_charges))
                        current_room_basic = r_sub["roomBasicInfo"]
                        current_charges = []
                    elif "dailyCharge" in r_sub and isinstance(r_sub["dailyCharge"], dict):
                        if current_room_basic is None:
                            current_room_basic = {}
                        current_charges.append(r_sub["dailyCharge"])
                if current_room_basic is not None and current_charges:
                    room_entries.append((current_room_basic, current_charges))

        if not basic_info or not room_entries:
            return []

        hotel_no = str(basic_info.get("hotelNo", ""))
        hotel_name = str(basic_info.get("hotelName", "")).strip()
        if not hotel_name:
            return []

        lat = _to_float(basic_info.get("latitude"))
        lon = _to_float(basic_info.get("longitude"))
        access_text = basic_info.get("access") or basic_info.get("nearestStation")
        station_name, walk_min = parse_station_walk_text(access_text)
        if station_name is None and basic_info.get("nearestStation"):
            station_name = str(basic_info["nearestStation"])

        # Rakuten reviewAverage is 0..5 scale -> normalize to 10-point or keep consistent 5->10?
        # Keep raw 5-point * 2 or raw? Let's normalize 5-point Rakuten scale to 10-point if <=5.0 so cross-OTA average is consistent, or keep <=5 as *2:
        raw_rating = _to_float(basic_info.get("reviewAverage"))
        rating_10 = round(raw_rating * 2.0, 2) if (raw_rating and raw_rating <= 5.0) else raw_rating
        review_cnt = _to_int(basic_info.get("reviewCount"))
        area_name = basic_info.get("address2") or basic_info.get("address1")
        hotel_special = str(basic_info.get("hotelSpecial") or "")

        results: list[PlatformOffer] = []
        for idx, (r_basic, daily_charges) in enumerate(room_entries):
            total_jpy = _extract_rakuten_room_total_jpy(
                daily_charges, nights=stay.nights, adults=query.room.adults
            )
            if total_jpy is None or total_jpy <= 0:
                continue

            room_name = str(r_basic.get("roomName") or "").strip()
            plan_name = str(r_basic.get("planName") or "").strip()
            with_bath_hint = ""
            # Rakuten roomBasicInfo sometimes includes withToilet / withBath flags or facility text
            if r_basic.get("withBath") in (1, "1", True, "あり"):
                with_bath_hint = "バス・トイレ付"
            elif r_basic.get("withBath") in (0, "0", False, "なし"):
                with_bath_hint = "風呂なし"

            # Classify room/plan-specific signals first so property-wide hotelSpecial blurbs
            # (e.g., "一部客室はバスなし") never falsely override an explicitly en-suite room.
            room_plan_desc = " / ".join(
                part for part in (plan_name, with_bath_hint) if part
            )
            cls = classify_room_and_bathroom(
                hotel_name=hotel_name,
                room_type=room_name,
                plan_description=room_plan_desc,
                exclude_guesthouses=query.room.exclude_guesthouses,
            )
            if cls.bathroom_status.value == "unknown" and hotel_special:
                fallback_desc = " / ".join(
                    part for part in (plan_name, with_bath_hint, hotel_special) if part
                )
                cls = classify_room_and_bathroom(
                    hotel_name=hotel_name,
                    room_type=room_name,
                    plan_description=fallback_desc,
                    exclude_guesthouses=query.room.exclude_guesthouses,
                )

            reserve_url = (
                r_basic.get("reserveUrl")
                or basic_info.get("planListUrl")
                or basic_info.get("hotelInformationUrl")
                or f"https://travel.rakuten.co.jp/HOTEL/{hotel_no}/"
            )

            price = build_price_breakdown(
                total_price_jpy=total_jpy,
                nights=stay.nights,
                adults=query.room.adults,
                city=query.location.city,
                jpy_to_krw_rate=query.jpy_to_krw_rate,
                taxes_and_fees_included=True,
            )

            plan_id = r_basic.get("planId") or idx
            results.append(
                PlatformOffer(
                    provider=PlatformId.RAKUTEN,
                    external_id=f"rak_{hotel_no}_{plan_id}",
                    checkin=stay.checkin,
                    checkout=stay.checkout,
                    nights=stay.nights,
                    raw_name=hotel_name,
                    name_ja=hotel_name,
                    normalized_name_key=normalize_stay_name(hotel_name, hotel_name),
                    room_type_text=room_name,
                    plan_description=plan_name,
                    is_private_room=cls.is_private_room,
                    bathroom_status=cls.bathroom_status,
                    classification_evidence=cls.evidence,
                    area_name=str(area_name) if area_name else None,
                    lat=lat,
                    lon=lon,
                    location_precision=LocationPrecision.EXACT,
                    station_walk_text=str(access_text) if access_text else None,
                    parsed_station_walk_minutes=walk_min,
                    parsed_station_name=station_name,
                    rating=rating_10,
                    review_count=review_cnt,
                    price=price,
                    login_context=LoginContext.PUBLIC_API,
                    deeplink_url=str(reserve_url),
                    fetched_at=now,
                    from_cache=from_cache,
                )
            )

        return results

    async def healthcheck(self) -> dict[str, Any]:
        return {
            "provider": self.provider_id.value,
            "configured": self.settings.has_rakuten_key,
            "endpoint": self.vacant_endpoint,
        }


def _extract_rakuten_room_total_jpy(
    daily_charges: dict[str, Any] | list[dict[str, Any]], *, nights: int, adults: int
) -> int | None:
    """Normalize Rakuten `dailyCharge` (`chargeFlag`: 0=per-person, 1=per-room) into full-stay room total JPY.

    Handles both single-dict `dailyCharge` (containing full-stay `total` or nightly `rakutenCharge`)
    and multi-night lists of per-day `dailyCharge` objects belonging to the same room/plan.
    """
    charge_list = [daily_charges] if isinstance(daily_charges, dict) else [
        c for c in daily_charges if isinstance(c, dict)
    ]
    if not charge_list:
        return None

    # Rakuten official convention: chargeFlag=0 (or omitted) is per-person, chargeFlag=1 is per-room
    first_flag = _to_int(charge_list[0].get("chargeFlag"))
    is_per_person = first_flag != 1

    # 1. If Rakuten provides stay `total`, prefer it (avoiding double-counting across multi-night blocks)
    for dc in charge_list:
        total_val = _to_int(dc.get("total"))
        if total_val is not None and total_val > 0:
            flag = _to_int(dc.get("chargeFlag"))
            per_person = flag != 1
            return total_val * max(1, adults) if per_person else total_val

    # 2. If multiple per-night `rakutenCharge` entries match `nights`, sum them accurately
    nightly_vals = [
        _to_int(dc.get("rakutenCharge"))
        for dc in charge_list
        if (_to_int(dc.get("rakutenCharge")) or 0) > 0
    ]
    if nightly_vals:
        if len(nightly_vals) >= max(1, nights):
            raw_sum = sum(v for v in nightly_vals[: max(1, nights)] if v is not None)
            return raw_sum * max(1, adults) if is_per_person else raw_sum
        first_nightly = nightly_vals[0]
        assert first_nightly is not None
        room_nightly = first_nightly * max(1, adults) if is_per_person else first_nightly
        return room_nightly * max(1, nights)

    return None


def _to_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _to_int(val: Any) -> int | None:
    if val is None or val == "":
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None
