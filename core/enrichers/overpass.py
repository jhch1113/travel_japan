"""OpenStreetMap Overpass API spatial enricher with 30-day SQLite coordinate-grid cache.

Enriches stay candidates with:
- 400m radius convenience stores (`shop=convenience`) and supermarkets (`shop=supermarket`)
- 800m radius railway/subway stations and exits (`railway=station|subway_entrance`, `public_transport=station`)
- Shortest straight-line distances and estimated walking minutes
"""

from __future__ import annotations

from typing import Any

import httpx

from core.cache.sqlite_cache import SQLiteCache, make_cache_key
from core.config import AppSettings
from core.enrichers.transit import (
    haversine_distance_m,
    straight_line_to_walk_minutes,
)
from core.models.offer import LocationPrecision, PlatformOffer
from core.models.query import SearchQuery
from core.models.result import NearbySummary


DEFAULT_OVERPASS_API_URL = "https://overpass-api.de/api/interpreter"
FALLBACK_OVERPASS_API_URLS: tuple[str, ...] = (
    "https://overpass.kumi.systems/api/interpreter",
    "https://lz4.overpass-api.de/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
)


class OverpassEnricher:
    """Free OpenStreetMap Overpass spatial enricher backed by persistent SQLite cache."""

    def __init__(
        self,
        settings: AppSettings,
        cache: SQLiteCache,
        http_client: httpx.AsyncClient | None = None,
        fallback_urls: tuple[str, ...] | None = None,
    ) -> None:
        self.settings = settings
        self.cache = cache
        self._client = http_client
        self._fallback_urls = fallback_urls
        # Remember healthy vs failing endpoints within this process so dead mirrors don't stall every hotel
        self._preferred_endpoint: str | None = None
        self._failed_endpoints: set[str] = set()
        self._failed_coords: set[str] = set()

    @staticmethod
    def quantize_coords(lat: float, lon: float) -> tuple[float, float]:
        """Quantize coordinates to 4 decimal places (~11m grid) to maximize local cache hits across OTAs."""
        return round(lat, 4), round(lon, 4)

    def _build_overpass_ql(
        self,
        lat: float,
        lon: float,
        shop_radius_m: int,
        station_radius_m: int,
    ) -> str:
        # Use universal, indexed exact tag lookups on nodes & ways (compatible across all Overpass mirrors)
        return (
            "[out:json][timeout:10];"
            "("
            f'node["shop"="convenience"](around:{shop_radius_m},{lat},{lon});'
            f'way["shop"="convenience"](around:{shop_radius_m},{lat},{lon});'
            f'node["shop"="supermarket"](around:{shop_radius_m},{lat},{lon});'
            f'way["shop"="supermarket"](around:{shop_radius_m},{lat},{lon});'
            f'node["railway"="subway_entrance"](around:{station_radius_m},{lat},{lon});'
            f'node["railway"="station"](around:{station_radius_m},{lat},{lon});'
            f'way["railway"="station"](around:{station_radius_m},{lat},{lon});'
            f'node["railway"="halt"](around:{station_radius_m},{lat},{lon});'
            f'node["public_transport"="station"](around:{station_radius_m},{lat},{lon});'
            f'way["public_transport"="station"](around:{station_radius_m},{lat},{lon});'
            ");"
            "out center tags;"
        )

    def _candidate_endpoints(self) -> list[str]:
        primary = self.settings.overpass_api_url.strip()
        if self._fallback_urls is not None:
            extras = [u for u in self._fallback_urls if u != primary]
        elif primary == DEFAULT_OVERPASS_API_URL:
            extras = list(FALLBACK_OVERPASS_API_URLS)
        else:
            extras = []
        ordered = [primary, *extras]
        # Promote last known working mirror to the front and skip mirrors that already failed in this run
        if self._preferred_endpoint and self._preferred_endpoint in ordered:
            ordered = [self._preferred_endpoint] + [
                u for u in ordered if u != self._preferred_endpoint
            ]
        healthy = [u for u in ordered if u not in self._failed_endpoints]
        return healthy if healthy else ordered[:1]

    def cache_key_for(
        self,
        lat: float,
        lon: float,
        shop_radius_m: int,
        station_radius_m: int,
    ) -> str:
        q_lat, q_lon = self.quantize_coords(lat, lon)
        return make_cache_key(
            "overpass_poi_v1",
            {
                "lat": q_lat,
                "lon": q_lon,
                "shop_r": shop_radius_m,
                "station_r": station_radius_m,
            },
        )

    async def fetch_pois(
        self,
        lat: float,
        lon: float,
        *,
        shop_radius_m: int = 400,
        station_radius_m: int = 800,
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        q_lat, q_lon = self.quantize_coords(lat, lon)
        cache_key = self.cache_key_for(q_lat, q_lon, shop_radius_m, station_radius_m)

        if not force_refresh:
            cached = self.cache.get(cache_key)
            if cached is not None and isinstance(cached.get("elements"), list):
                return cached["elements"]
            if cache_key in self._failed_coords:
                raise httpx.ReadTimeout("Overpass mirror recently timed out for this coordinate")

        ql = self._build_overpass_ql(q_lat, q_lon, shop_radius_m, station_radius_m)
        owns_client = self._client is None
        client = self._client or httpx.AsyncClient(
            timeout=8.0,
            headers={"User-Agent": "StayFinder-Japan-Local/0.1 (OpenSource Local Research Tool)"},
        )
        endpoints = self._candidate_endpoints()
        last_exc: Exception | None = None
        try:
            for endpoint in endpoints:
                try:
                    resp = await client.post(endpoint, data={"data": ql})
                    if resp.status_code in (429, 500, 502, 503, 504):
                        resp.raise_for_status()
                    resp.raise_for_status()
                    payload = resp.json()
                    elements = payload.get("elements", [])
                    if not isinstance(elements, list):
                        raise ValueError("Invalid Overpass response: missing elements list")
                    self._preferred_endpoint = endpoint
                    self._failed_endpoints.discard(endpoint)
                    self.cache.set(
                        cache_key,
                        "overpass_poi_v1",
                        {"elements": elements},
                        ttl_seconds=self.settings.overpass_ttl_seconds,
                    )
                    return elements
                except (httpx.TimeoutException, httpx.ConnectError, httpx.HTTPStatusError, ValueError) as exc:
                    last_exc = exc
                    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code not in (
                        429,
                        500,
                        502,
                        503,
                        504,
                    ):
                        raise
                    self._failed_endpoints.add(endpoint)
                    continue
            self._failed_coords.add(cache_key)
            assert last_exc is not None
            raise last_exc
        finally:
            if owns_client:
                await client.aclose()

    async def enrich_offer_nearby(
        self,
        offer: PlatformOffer,
        query: SearchQuery,
        base_summary: NearbySummary,
    ) -> NearbySummary:
        """Enrich offer coordinates with Overpass convenience/supermarket and station metrics."""
        if offer.lat is None or offer.lon is None:
            return base_summary

        is_approx = offer.location_precision == LocationPrecision.APPROXIMATE
        # If coordinates are masked (Airbnb approximate circle ~150m), add a small search buffer
        approx_buffer_m = 150 if is_approx else 0
        shop_r = query.location.max_convenience_or_mart_distance_m + approx_buffer_m
        station_r = query.location.max_station_distance_m + approx_buffer_m

        try:
            elements = await self.fetch_pois(
                offer.lat,
                offer.lon,
                shop_radius_m=shop_r,
                station_radius_m=station_r,
                force_refresh=query.force_refresh,
            )
        except Exception as exc:  # noqa: BLE001
            # Graceful fallback: preserve provider transit text without crashing the pipeline
            fallback_note = f"Overpass 조회 생략(네트워크 일시 지연: {exc.__class__.__name__})"
            if base_summary.overpass_note:
                fallback_note = f"{base_summary.overpass_note} / {fallback_note}"
            return base_summary.model_copy(update={"overpass_note": fallback_note})

        conv_count = 0
        mart_count = 0
        nearest_shop_dist: int | None = None
        nearest_shop_name: str | None = None

        station_count = 0
        nearest_st_dist: int | None = None
        nearest_st_name: str | None = None

        for el in elements:
            if not isinstance(el, dict):
                continue
            tags = el.get("tags") or {}
            el_lat, el_lon = _extract_element_lat_lon(el)
            if el_lat is None or el_lon is None:
                continue

            dist_m = int(round(haversine_distance_m(offer.lat, offer.lon, el_lat, el_lon)))
            name = (
                tags.get("name:ko")
                or tags.get("name:en")
                or tags.get("name")
                or tags.get("brand")
            )

            shop_type = tags.get("shop")
            if shop_type in ("convenience", "supermarket") and dist_m <= shop_r:
                if shop_type == "convenience":
                    conv_count += 1
                    default_label = "편의점(OSM)"
                else:
                    mart_count += 1
                    default_label = "슈퍼마켓(OSM)"

                if nearest_shop_dist is None or dist_m < nearest_shop_dist:
                    nearest_shop_dist = dist_m
                    nearest_shop_name = str(name) if name else default_label

            is_station = (
                tags.get("railway") in ("station", "subway_entrance", "halt")
                or tags.get("public_transport") == "station"
            )
            if is_station and dist_m <= station_r:
                station_count += 1
                if nearest_st_dist is None or dist_m < nearest_st_dist:
                    nearest_st_dist = dist_m
                    nearest_st_name = str(name) if name else "전철역/출구(OSM)"

        # Combine OSM station metrics with parsed provider transit text
        final_st_name = nearest_st_name or base_summary.nearest_station_name
        final_st_dist = (
            nearest_st_dist
            if nearest_st_dist is not None
            else base_summary.nearest_station_distance_m
        )
        osm_walk_min = (
            straight_line_to_walk_minutes(nearest_st_dist)
            if nearest_st_dist is not None
            else None
        )
        # Prefer parsed provider walk minutes if available, otherwise OSM estimated walk minutes
        final_walk_min = (
            base_summary.estimated_station_walk_minutes
            if base_summary.estimated_station_walk_minutes is not None
            else osm_walk_min
        )

        meets_station = False
        if nearest_st_dist is not None and nearest_st_dist <= station_r:
            meets_station = True
        if (
            final_walk_min is not None
            and final_walk_min <= query.location.max_station_walk_minutes
        ):
            meets_station = True

        meets_conv = (
            (conv_count + mart_count) > 0
            if query.location.require_convenience_or_mart
            else True
        )

        note = base_summary.overpass_note
        if is_approx:
            note = f"예약 전 마스킹 좌표(approximate) 보정 반경({shop_r}m) 집계"

        return base_summary.model_copy(
            update={
                "nearest_station_name": final_st_name,
                "nearest_station_distance_m": final_st_dist,
                "estimated_station_walk_minutes": final_walk_min,
                "station_count_within_800m": station_count,
                "convenience_count_within_400m": conv_count,
                "supermarket_count_within_400m": mart_count,
                "nearest_convenience_or_mart_name": nearest_shop_name,
                "nearest_convenience_or_mart_distance_m": nearest_shop_dist,
                "meets_station_criteria": meets_station,
                "meets_convenience_criteria": meets_conv,
                "overpass_enriched": True,
                "overpass_note": note,
            }
        )


def _extract_element_lat_lon(el: dict[str, Any]) -> tuple[float | None, float | None]:
    if "lat" in el and "lon" in el:
        return float(el["lat"]), float(el["lon"])
    center = el.get("center")
    if isinstance(center, dict) and "lat" in center and "lon" in center:
        return float(center["lat"]), float(center["lon"])
    return None, None
