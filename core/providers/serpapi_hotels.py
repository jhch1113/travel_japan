"""SerpApi Google Hotels adapter extracting Booking.com, Agoda, and Hotels.com offers.

Features:
- Deterministic SHA-256 parameter SQLite caching (default 6h TTL, `--force-refresh` override)
- Zero secret leakage in cache keys or diagnostic output
- Distinguishes tax-inclusive total (`total_rate.extracted_lowest`) from pre-tax fallback
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
import re
from typing import Any
from urllib.parse import urlparse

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
from core.providers.deeplinks import build_platform_deeplink


SERPAPI_ENDPOINT = "https://serpapi.com/search.json"


_JPY_STR_RE = re.compile(r"[¥￥]\s*([0-9][0-9,]*)")


def map_ota_source_to_platform(
    source_name: str, link_url: str | None = None
) -> PlatformId | None:
    """Map Google Hotels vendor strings (or fallback link domains) to supported target OTA PlatformIds."""
    s = source_name.strip().lower()
    if "booking.com" in s or s == "booking":
        return PlatformId.BOOKING
    if "agoda" in s:
        return PlatformId.AGODA
    if "hotels.com" in s or s == "hotels":
        return PlatformId.HOTELS
    if "rakuten" in s or "楽天" in s:
        return PlatformId.RAKUTEN

    if link_url:
        host = (urlparse(link_url).hostname or "").lower()
        if host.endswith("booking.com"):
            return PlatformId.BOOKING
        if host.endswith("agoda.com"):
            return PlatformId.AGODA
        if host.endswith("hotels.com"):
            return PlatformId.HOTELS
        if host.endswith("rakuten.co.jp"):
            return PlatformId.RAKUTEN
    return None


class SerpApiHotelsProvider(BaseProvider):
    """Aggregated OTA search provider powered by SerpApi's `google_hotels` engine."""

    provider_id = PlatformId.BOOKING  # Multi-OTA aggregator (Booking, Agoda, Hotels.com)

    def __init__(
        self,
        settings: AppSettings,
        cache: SQLiteCache,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings
        self.cache = cache
        self._client = http_client
        self.live_http_calls: int = 0

    def _effective_max_per_night_jpy(
        self, query: SearchQuery, stay: DateStay
    ) -> int | None:
        limits: list[int] = []
        if query.room.max_per_night_jpy is not None:
            limits.append(query.room.max_per_night_jpy)
        if query.room.max_per_night_krw is not None:
            limits.append(int(round(query.room.max_per_night_krw / query.jpy_to_krw_rate)))
        if query.room.max_total_jpy is not None:
            limits.append(int(round(query.room.max_total_jpy / max(1, stay.nights))))
        if query.room.max_total_krw is not None:
            limits.append(
                int(round((query.room.max_total_krw / query.jpy_to_krw_rate) / max(1, stay.nights)))
            )
        if not limits:
            return None
        # Round UP to nearest ¥100 bucket so tiny daily FX drift (e.g. 8.32 -> 8.31)
        # doesn't bust the SerpApi SQLite cache while exact KRW post-filtering still applies.
        raw_min = min(limits)
        return int(math.ceil(raw_min / 100.0) * 100)

    def _build_query_params(self, query: SearchQuery, stay: DateStay) -> dict[str, Any]:
        city_key = query.location.city.lower()
        city_meta = CITY_DEFAULTS.get(city_key, {"display_en": query.location.city.title()})
        city_en = city_meta.get("display_en", query.location.city.title())

        # Include a single priority hub when specified, but avoid joining 2+ hubs
        # ("Shinjuku Shibuya Tokyo Japan") which severely starves Google Hotels results.
        hubs = [h.strip().title() for h in query.location.priority_hubs if h.strip()]
        if len(hubs) == 1:
            search_q = f"{hubs[0]} {city_en} Japan"
        else:
            search_q = f"{city_en} Japan"

        params: dict[str, Any] = {
            "engine": "google_hotels",
            "q": search_q,
            "check_in_date": stay.checkin.isoformat(),
            "check_out_date": stay.checkout.isoformat(),
            "adults": query.room.adults,
            "currency": "JPY",
            "gl": "jp",
            "hl": "en",
            "sort_by": 3,  # 3 = Lowest price
        }

        # Map 10-point min_rating onto Google Hotels 5-point rating filter (7=3.5+, 8=4.0+, 9=4.5+)
        if query.room.min_rating is not None:
            if query.room.min_rating >= 9.0:
                params["rating"] = 9
            elif query.room.min_rating >= 8.0:
                params["rating"] = 8
            elif query.room.min_rating >= 7.0:
                params["rating"] = 7

        max_night_jpy = self._effective_max_per_night_jpy(query, stay)
        if max_night_jpy is not None:
            params["max_price"] = max_night_jpy

        # Exclude ¥1,500~¥3,000 capsules/dormitories from flooding lowest-price page 1 while keeping
        # affordable 2-3 star business hotels, mansions, and apartment hotels eligible.
        if query.room.private_room_only and (max_night_jpy is None or max_night_jpy >= 4000):
            params["min_price"] = 3500

        api_key = self.settings.get_serpapi_key()
        if api_key:
            params["api_key"] = api_key
        return params

    def _build_detail_params(
        self, property_token: str, query: SearchQuery, stay: DateStay
    ) -> dict[str, Any]:
        city_key = query.location.city.lower()
        city_meta = CITY_DEFAULTS.get(city_key, {"display_en": query.location.city.title()})
        city_en = city_meta.get("display_en", query.location.city.title())
        params: dict[str, Any] = {
            "engine": "google_hotels",
            "q": f"{city_en} Japan",
            "property_token": property_token,
            "check_in_date": stay.checkin.isoformat(),
            "check_out_date": stay.checkout.isoformat(),
            "adults": query.room.adults,
            "currency": "JPY",
            "gl": "jp",
            "hl": "en",
        }
        api_key = self.settings.get_serpapi_key()
        if api_key:
            params["api_key"] = api_key
        return params

    def detail_cache_key_for(
        self, property_token: str, query: SearchQuery, stay: DateStay
    ) -> str:
        params = self._build_detail_params(property_token, query, stay)
        return make_cache_key("serpapi_google_hotels_detail_v1", params)

    async def fetch_property_details(
        self,
        property_token: str,
        query: SearchQuery,
        stay: DateStay,
        *,
        fallback_name: str | None = None,
        fallback_lat: float | None = None,
        fallback_lon: float | None = None,
        fallback_rating: float | None = None,
        fallback_station_text: str | None = None,
    ) -> list[PlatformOffer]:
        """Fetch per-OTA (`booking`, `agoda`, `hotels`, `rakuten`) price breakdown for a `property_token`."""
        if not self.settings.has_serpapi_key or not property_token:
            return []

        cache_key = self.detail_cache_key_for(property_token, query, stay)
        cached_payload = None if query.force_refresh else self.cache.get(cache_key)
        from_cache = cached_payload is not None

        if cached_payload is None:
            owns_client = self._client is None
            client = self._client or httpx.AsyncClient(timeout=20.0)
            try:
                params = self._build_detail_params(property_token, query, stay)
                resp = await client.get(SERPAPI_ENDPOINT, params=params)
                self.live_http_calls += 1
                resp.raise_for_status()
                cached_payload = resp.json()
                if isinstance(cached_payload, dict) and cached_payload.get("error"):
                    raise RuntimeError(f"SerpApi detail error: {cached_payload['error']}")
                self.cache.set(
                    cache_key,
                    "serpapi_google_hotels_detail_v1",
                    cached_payload,
                    ttl_seconds=self.settings.cache_ttl_seconds,
                )
            finally:
                if owns_client:
                    await client.aclose()

        if not isinstance(cached_payload, dict):
            return []

        item = dict(cached_payload)
        item.setdefault("property_token", property_token)
        if fallback_name and not item.get("name"):
            item["name"] = fallback_name
        if (fallback_lat is not None and fallback_lon is not None) and not item.get("gps_coordinates"):
            item["gps_coordinates"] = {"latitude": fallback_lat, "longitude": fallback_lon}
        if fallback_rating is not None and item.get("overall_rating") is None:
            # Convert back to 5-pt if fallback_rating is 10-pt
            item["overall_rating"] = fallback_rating / 2.0 if fallback_rating > 5.0 else fallback_rating
        item["_from_cache"] = from_cache
        item["_fallback_station_text"] = fallback_station_text

        offers = self.normalize(item, query, stay)
        # Keep only concrete OTA offers from detail breakdown (avoid duplicate generic google_hotels offer)
        ota_offers = [o for o in offers if o.provider != PlatformId.GOOGLE_HOTELS]
        return ota_offers or offers

    def cache_key_for(self, query: SearchQuery, stay: DateStay) -> str:
        params = self._build_query_params(query, stay)
        return make_cache_key("serpapi_google_hotels_v1", params)

    async def search(
        self,
        query: SearchQuery,
        stay: DateStay,
    ) -> list[PlatformOffer]:
        if not self.settings.has_serpapi_key:
            return []

        cache_key = self.cache_key_for(query, stay)
        cached_payload = None if query.force_refresh else self.cache.get(cache_key)
        from_cache = cached_payload is not None

        if cached_payload is None:
            owns_client = self._client is None
            client = self._client or httpx.AsyncClient(timeout=20.0)
            try:
                params = self._build_query_params(query, stay)
                resp = await client.get(SERPAPI_ENDPOINT, params=params)
                self.live_http_calls += 1
                resp.raise_for_status()
                cached_payload = resp.json()
                if isinstance(cached_payload, dict) and cached_payload.get("error"):
                    raise RuntimeError(f"SerpApi error: {cached_payload['error']}")
                self.cache.set(
                    cache_key,
                    "serpapi_google_hotels_v1",
                    cached_payload,
                    ttl_seconds=self.settings.cache_ttl_seconds,
                )
            finally:
                if owns_client:
                    await client.aclose()

        properties = cached_payload.get("properties", [])
        offers: list[PlatformOffer] = []
        for prop in properties:
            if not isinstance(prop, dict):
                continue
            prop_copy = dict(prop)
            prop_copy["_from_cache"] = from_cache
            offers.extend(self.normalize(prop_copy, query, stay))
        return offers

    def normalize(
        self,
        raw_item: dict[str, Any],
        query: SearchQuery,
        stay: DateStay,
    ) -> list[PlatformOffer]:
        """Extract per-OTA offers (Booking.com, Agoda, Hotels.com) from a Google Hotels property item."""
        now = datetime.now(timezone.utc)
        from_cache = bool(raw_item.get("_from_cache", False))
        prop_name = str(raw_item.get("name") or "").strip()
        if not prop_name:
            return []

        raw_prop_token = str(raw_item.get("property_token") or "").strip() or None
        prop_token = raw_prop_token or prop_name
        prop_type = str(raw_item.get("type") or "hotel")
        description = str(raw_item.get("description") or "")
        amenities = [str(a) for a in (raw_item.get("amenities") or []) if a]

        gps = raw_item.get("gps_coordinates") or {}
        lat = _safe_float(gps.get("latitude"))
        lon = _safe_float(gps.get("longitude"))

        # Check nearby_places in SerpApi response for transit walk info
        station_text = raw_item.get("_fallback_station_text")
        for np_item in raw_item.get("nearby_places") or []:
            if not isinstance(np_item, dict):
                continue
            np_name = str(np_item.get("name") or "")
            if "station" in np_name.lower() or "駅" in np_name:
                for tr in np_item.get("transportations") or []:
                    if isinstance(tr, dict) and str(tr.get("type", "")).lower() == "walking":
                        dur = str(tr.get("duration") or "")
                        station_text = f"{dur} walk from {np_name}"
                        break
            if station_text and station_text != raw_item.get("_fallback_station_text"):
                break

        station_name, walk_min = parse_station_walk_text(station_text)

        raw_rating = _safe_float(raw_item.get("overall_rating"))
        # Google Hotels rating is out of 5.0 -> normalize to 10-point scale for uniform cross-platform display
        rating_10 = (
            round(raw_rating * 2.0, 2)
            if (raw_rating is not None and raw_rating <= 5.0)
            else raw_rating
        )
        reviews = _safe_int(raw_item.get("reviews"))

        # Gather vendor price blocks from `prices` and `featured_prices`
        vendor_blocks: list[dict[str, Any]] = []
        for list_key in ("featured_prices", "prices"):
            items = raw_item.get(list_key)
            if isinstance(items, list):
                vendor_blocks.extend(x for x in items if isinstance(x, dict))

        # Fallback if SerpApi list response only includes top-level `total_rate`/`rate_per_night`
        # (standard Google Hotels list search often omits per-OTA `prices`/`featured_prices`)
        is_list_level_fallback = False
        if not vendor_blocks and (
            raw_item.get("source")
            or raw_item.get("total_rate")
            or raw_item.get("rate_per_night")
        ):
            vendor_blocks.append(raw_item)
            is_list_level_fallback = True

        results: list[PlatformOffer] = []
        seen_providers: set[PlatformId] = set()

        for v_block in vendor_blocks:
            source_str = str(v_block.get("source") or "")
            v_link = str(v_block.get("link") or raw_item.get("link") or "")
            platform = map_ota_source_to_platform(source_str, link_url=v_link or None)
            if platform is None:
                if is_list_level_fallback:
                    platform = PlatformId.GOOGLE_HOTELS
                else:
                    continue

            # Extract room-level offers inside `rooms` if present, otherwise vendor-level rate
            rooms_list = v_block.get("rooms")
            candidate_entries: list[tuple[str, dict[str, Any], str | None]] = []
            if isinstance(rooms_list, list) and rooms_list:
                for rm in rooms_list:
                    if isinstance(rm, dict):
                        candidate_entries.append(
                            (
                                str(rm.get("name") or ""),
                                rm,
                                rm.get("link") or v_block.get("link") or raw_item.get("link"),
                            )
                        )
            else:
                candidate_entries.append(
                    (
                        str(v_block.get("room_type") or prop_type),
                        v_block,
                        v_block.get("link") or raw_item.get("link"),
                    )
                )

            for room_label, rate_holder, link_url in candidate_entries:
                total_jpy, taxes_included = _extract_serpapi_total_jpy(
                    rate_holder,
                    fallback_holder=raw_item,
                    nights=stay.nights,
                    adults=query.room.adults,
                )
                if total_jpy is None or total_jpy <= 0:
                    continue

                cls = classify_room_and_bathroom(
                    hotel_name=prop_name,
                    room_type=room_label,
                    plan_description=description,
                    amenities=amenities,
                    exclude_guesthouses=query.room.exclude_guesthouses,
                    is_property_level_fallback=is_list_level_fallback,
                )

                if link_url:
                    deeplink = str(link_url)
                elif platform == PlatformId.GOOGLE_HOTELS:
                    deeplink = build_platform_deeplink(PlatformId.BOOKING, query, stay).url
                else:
                    deeplink = build_platform_deeplink(platform, query, stay).url

                price = build_price_breakdown(
                    total_price_jpy=total_jpy,
                    nights=stay.nights,
                    adults=query.room.adults,
                    city=query.location.city,
                    jpy_to_krw_rate=query.jpy_to_krw_rate,
                    taxes_and_fees_included=taxes_included,
                )

                ext_id = f"serp_{platform.value}_{prop_token[:24]}"
                if platform in seen_providers:
                    ext_id = f"{ext_id}_{len(results)}"
                seen_providers.add(platform)

                results.append(
                    PlatformOffer(
                        provider=platform,
                        external_id=ext_id,
                        checkin=stay.checkin,
                        checkout=stay.checkout,
                        nights=stay.nights,
                        raw_name=prop_name,
                        normalized_name_key=normalize_stay_name(prop_name),
                        room_type_text=room_label,
                        plan_description=description,
                        amenities=amenities,
                        is_private_room=cls.is_private_room,
                        bathroom_status=cls.bathroom_status,
                        classification_evidence=cls.evidence,
                        lat=lat,
                        lon=lon,
                        location_precision=LocationPrecision.EXACT,
                        station_walk_text=station_text,
                        parsed_station_walk_minutes=walk_min,
                        parsed_station_name=station_name,
                        rating=rating_10,
                        review_count=reviews,
                        price=price,
                        login_context=LoginContext.PUBLIC_API,
                        deeplink_url=deeplink,
                        property_token=raw_prop_token,
                        fetched_at=now,
                        from_cache=from_cache,
                    )
                )

        return results

    async def healthcheck(self) -> dict[str, Any]:
        return {
            "provider": "serpapi_google_hotels",
            "configured": self.settings.has_serpapi_key,
            "endpoint": SERPAPI_ENDPOINT,
        }


def _extract_serpapi_total_jpy(
    holder: dict[str, Any],
    *,
    fallback_holder: dict[str, Any],
    nights: int,
    adults: int,
) -> tuple[int | None, bool]:
    """Return (total_price_jpy, taxes_and_fees_included) from SerpApi price blocks."""
    # Note: SerpApi returns rates for the requested room occupancy (`adults` query param), NOT per-person.
    for obj in (holder, fallback_holder):
        total_rate = obj.get("total_rate")
        if isinstance(total_rate, dict):
            lowest = (
                _safe_int(total_rate.get("extracted_lowest"))
                or _safe_int(total_rate.get("extracted_display_price"))
                or _parse_yen_str(total_rate.get("lowest"))
                or _parse_yen_str(total_rate.get("display_price"))
            )
            if lowest and lowest > 0:
                return lowest, True
            before_tax = _safe_int(
                total_rate.get("extracted_before_taxes_fees")
            ) or _parse_yen_str(total_rate.get("before_taxes_fees"))
            if before_tax and before_tax > 0:
                return before_tax, False

        per_night = obj.get("rate_per_night")
        if isinstance(per_night, dict):
            lowest_n = (
                _safe_int(per_night.get("extracted_lowest"))
                or _safe_int(per_night.get("extracted_display_price"))
                or _parse_yen_str(per_night.get("lowest"))
                or _parse_yen_str(per_night.get("display_price"))
            )
            if lowest_n and lowest_n > 0:
                return lowest_n * max(1, nights), True
            before_n = _safe_int(
                per_night.get("extracted_before_taxes_fees")
            ) or _parse_yen_str(per_night.get("before_taxes_fees"))
            if before_n and before_n > 0:
                return before_n * max(1, nights), False

        direct_num = _safe_int(obj.get("extracted_price")) or _parse_yen_str(
            obj.get("price")
        )
        if direct_num and direct_num > 0:
            # In featured_prices.rooms, extracted_price is nightly rate unless total_rate is set
            return direct_num * max(1, nights), True

    return None, True


def _parse_yen_str(val: Any) -> int | None:
    if not isinstance(val, str):
        return None
    m = _JPY_STR_RE.search(val)
    if not m:
        return None
    return int(m.group(1).replace(",", ""))


def _safe_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _safe_int(val: Any) -> int | None:
    if val is None or val == "":
        return None
    try:
        return int(round(float(val)))
    except (TypeError, ValueError):
        return None
