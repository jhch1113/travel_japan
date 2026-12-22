"""SerpApi Google Flights adapter + multi-platform flight deeplink generator.

Features:
- Uses the existing `SERPAPI_API_KEY` (`engine=google_flights`) with deterministic SQLite TTL caching
- Zero-cost multi-platform flight deeplinks (Google Flights, Naver 항공, Skyscanner, Trip.com)
- Clean city -> IATA airport mapping for Japan destinations (`tokyo` -> `NRT,HND`, `osaka` -> `KIX`, etc.)
- Deterministic mock mode for zero-quota unit tests and pipeline verification
"""

from __future__ import annotations

from datetime import date
from typing import Any
from urllib.parse import quote

import httpx

from core.cache.sqlite_cache import SQLiteCache, make_cache_key
from core.config import AppSettings
from core.models.flight import (
    CompactOneWayLeg,
    FlightDeeplink,
    FlightLeg,
    FlightMatrixDaySnapshot,
    FlightOffer,
    FlightPriceInsights,
    FlightWindowResult,
)

SERPAPI_ENDPOINT = "https://serpapi.com/search.json"


# Destination city -> (SerpApi arrival_id, Naver/Trip city code, Skyscanner destination slug)
JAPAN_CITY_AIRPORTS: dict[str, dict[str, str]] = {
    "tokyo": {
        "arrival_id": "NRT,HND",
        "primary_airport": "NRT",
        "city_code": "TYO",
        "skyscanner_code": "tyoa",
        "label_ko": "도쿄(나리타/하네다)",
    },
    "osaka": {
        "arrival_id": "KIX",
        "primary_airport": "KIX",
        "city_code": "OSA",
        "skyscanner_code": "kix",
        "label_ko": "오사카(간사이)",
    },
    "kyoto": {
        "arrival_id": "KIX",
        "primary_airport": "KIX",
        "city_code": "OSA",
        "skyscanner_code": "kix",
        "label_ko": "교토(간사이)",
    },
    "fukuoka": {
        "arrival_id": "FUK",
        "primary_airport": "FUK",
        "city_code": "FUK",
        "skyscanner_code": "fuk",
        "label_ko": "후쿠오카",
    },
    "sapporo": {
        "arrival_id": "CTS",
        "primary_airport": "CTS",
        "city_code": "SPK",
        "skyscanner_code": "cts",
        "label_ko": "삿포로(신치토세)",
    },
    "okinawa": {
        "arrival_id": "OKA",
        "primary_airport": "OKA",
        "city_code": "OKA",
        "skyscanner_code": "oka",
        "label_ko": "오키나와(나하)",
    },
    "nagoya": {
        "arrival_id": "NGO",
        "primary_airport": "NGO",
        "city_code": "NGO",
        "skyscanner_code": "ngo",
        "label_ko": "나고야(주부)",
    },
}


def resolve_arrival_meta(city: str, arrival_id: str | None = None) -> dict[str, str]:
    city_key = city.strip().lower()
    meta = dict(
        JAPAN_CITY_AIRPORTS.get(
            city_key,
            {
                "arrival_id": "NRT,HND",
                "primary_airport": "NRT",
                "city_code": "TYO",
                "skyscanner_code": "tyoa",
                "label_ko": city.title(),
            },
        )
    )
    if arrival_id and arrival_id.strip():
        clean_id = ",".join(
            part.strip().upper() for part in arrival_id.split(",") if part.strip()
        )
        primary = clean_id.split(",")[0]
        meta["arrival_id"] = clean_id
        meta["primary_airport"] = primary
        if "," not in clean_id:
            meta["city_code"] = primary
            meta["skyscanner_code"] = primary.lower()
    return meta


def normalize_origin_code(origin: str) -> str:
    clean = ",".join(part.strip().upper() for part in origin.split(",") if part.strip())
    return clean or "ICN"


def build_flight_deeplinks(
    *,
    origin: str,
    city: str,
    outbound_date: date,
    return_date: date,
    adults: int = 1,
    nonstop_only: bool = True,
    arrival_id: str | None = None,
    google_flights_direct_url: str | None = None,
    outbound_times: str | None = None,
    return_times: str | None = None,
) -> list[FlightDeeplink]:
    """Build zero-cost pre-filtered search URLs for Google Flights, Naver 항공, Skyscanner, and Trip.com."""
    norm_origin = normalize_origin_code(origin)
    primary_origin = norm_origin.split(",")[0]
    arr_meta = resolve_arrival_meta(city, arrival_id)
    dest_code = arr_meta["city_code"]
    primary_dest = arr_meta["primary_airport"]

    stop_label = "직항 우선" if nonstop_only else "전체(경유 포함)"
    time_hint = ""
    if outbound_times or return_times:
        time_hint = f" · 희망시간(출발 {outbound_times or '전체'} / 귀국 {return_times or '전체'}, 사이트 내 재필터 필요)"
    summary = f"{norm_origin} → {arr_meta['arrival_id']} 왕복 · 성인 {adults}명 · {stop_label}{time_hint}"

    # 1. Google Flights
    if google_flights_direct_url:
        gf_url = google_flights_direct_url
    else:
        q_str = (
            f"Flights from {primary_origin} to {primary_dest} "
            f"on {outbound_date.isoformat()} through {return_date.isoformat()}"
        )
        if nonstop_only:
            q_str += " nonstop"
        gf_url = (
            "https://www.google.com/travel/flights"
            f"?hl=ko&gl=kr&curr=KRW&q={quote(q_str)}"
        )

    # 2. Naver 항공 (Naver Flights)
    ob_ymd = outbound_date.strftime("%Y%m%d")
    ret_ymd = return_date.strftime("%Y%m%d")
    naver_origin = "SEL" if "," in norm_origin and {"ICN", "GMP"}.issubset(set(norm_origin.split(","))) else primary_origin
    naver_url = (
        f"https://flight.naver.com/flights/international/"
        f"{naver_origin}-{dest_code}-{ob_ymd}/{dest_code}-{naver_origin}-{ret_ymd}"
        f"?adult={adults}&fareType=Y"
        + ("&isDirect=true" if nonstop_only else "")
    )

    # 3. Skyscanner Korea
    ob_yymmdd = outbound_date.strftime("%y%m%d")
    ret_yymmdd = return_date.strftime("%y%m%d")
    sky_origin = "sela" if naver_origin == "SEL" else primary_origin.lower()
    sky_url = (
        f"https://www.skyscanner.co.kr/transport/flights/"
        f"{sky_origin}/{arr_meta['skyscanner_code']}/{ob_yymmdd}/{ret_yymmdd}/"
        f"?adultsv2={adults}&cabinclass=economy&rtn=1"
        + ("&preferdirects=true" if nonstop_only else "&preferdirects=false")
    )

    # 4. Trip.com Korea
    trip_origin = "sel" if naver_origin == "SEL" else primary_origin.lower()
    trip_url = (
        "https://kr.trip.com/flights/showfarefirst"
        f"?dcity={trip_origin}&acity={dest_code.lower()}"
        f"&ddate={outbound_date.isoformat()}&rdate={return_date.isoformat()}"
        f"&triptype=rt&class=y&quantity={adults}"
        + ("&nonstoponly=on" if nonstop_only else "")
    )

    links = [
        FlightDeeplink(
            platform="google_flights",
            platform_label="Google Flights",
            outbound_date=outbound_date,
            return_date=return_date,
            origin=norm_origin,
            destination=arr_meta["arrival_id"],
            url=gf_url,
            filter_summary=summary,
        ),
        FlightDeeplink(
            platform="naver_flights",
            platform_label="네이버 항공권",
            outbound_date=outbound_date,
            return_date=return_date,
            origin=naver_origin,
            destination=dest_code,
            url=naver_url,
            filter_summary=summary,
        ),
        FlightDeeplink(
            platform="skyscanner",
            platform_label="스카이스캐너",
            outbound_date=outbound_date,
            return_date=return_date,
            origin=norm_origin,
            destination=arr_meta["arrival_id"],
            url=sky_url,
            filter_summary=summary,
        ),
        FlightDeeplink(
            platform="trip_com",
            platform_label="트립닷컴",
            outbound_date=outbound_date,
            return_date=return_date,
            origin=norm_origin,
            destination=dest_code,
            url=trip_url,
            filter_summary=summary,
        ),
    ]
    if "NRT" in arr_meta["arrival_id"].split(","):
        links.append(
            FlightDeeplink(
                platform="zipair",
                platform_label="ZIPAIR 공홈",
                outbound_date=outbound_date,
                return_date=return_date,
                origin=primary_origin,
                destination="NRT",
                url=f"https://www.zipair.net/ko?dep={primary_origin}&arr=NRT&depDate={outbound_date.isoformat()}&retDate={return_date.isoformat()}&adt={adults}",
                filter_summary=f"{primary_origin} → NRT 왕복 · 성인 {adults}명 · LCC 공홈 직판(위탁수하물 별도)",
            )
        )
    return links


class SerpApiFlightsProvider:
    """Round-trip flight search powered by SerpApi's `google_flights` engine."""

    def __init__(
        self,
        settings: AppSettings,
        cache: SQLiteCache,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings
        self.cache = cache
        self._client = http_client

    def build_query_params(
        self,
        *,
        origin: str,
        arrival_id: str,
        outbound_date: date,
        return_date: date,
        adults: int = 1,
        nonstop_only: bool = True,
        max_stops: int | None = None,
        outbound_times: str | None = None,
        return_times: str | None = None,
        currency: str = "KRW",
        deep_search: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "engine": "google_flights",
            "departure_id": normalize_origin_code(origin),
            "arrival_id": arrival_id,
            "outbound_date": outbound_date.isoformat(),
            "return_date": return_date.isoformat(),
            "type": 1,  # Round trip
            "adults": adults,
            "currency": currency,
            "hl": "ko",
            "gl": "kr",
        }
        # SerpApi Google Flights `stops`: 0=Any, 1=Nonstop only, 2=1 stop or fewer, 3=2 stops or fewer
        if max_stops is not None:
            if max_stops == 0:
                params["stops"] = 1
            elif max_stops == 1:
                params["stops"] = 2
            elif max_stops == 2:
                params["stops"] = 3
        elif nonstop_only:
            params["stops"] = 1

        if outbound_times and outbound_times.strip():
            params["outbound_times"] = outbound_times.strip()
        if return_times and return_times.strip():
            params["return_times"] = return_times.strip()
        if deep_search:
            params["deep_search"] = "true"

        api_key = self.settings.get_serpapi_key()
        if api_key:
            params["api_key"] = api_key
        return params

    def cache_key_for(
        self,
        *,
        origin: str,
        arrival_id: str,
        outbound_date: date,
        return_date: date,
        adults: int = 1,
        nonstop_only: bool = True,
        max_stops: int | None = None,
        outbound_times: str | None = None,
        return_times: str | None = None,
        currency: str = "KRW",
        deep_search: bool = False,
    ) -> str:
        params = self.build_query_params(
            origin=origin,
            arrival_id=arrival_id,
            outbound_date=outbound_date,
            return_date=return_date,
            adults=adults,
            nonstop_only=nonstop_only,
            max_stops=max_stops,
            outbound_times=outbound_times,
            return_times=return_times,
            currency=currency,
            deep_search=deep_search,
        )
        return make_cache_key("serpapi_google_flights_v1", params)

    def has_cached(
        self,
        *,
        origin: str,
        arrival_id: str,
        outbound_date: date,
        return_date: date,
        adults: int = 1,
        nonstop_only: bool = True,
        max_stops: int | None = None,
        outbound_times: str | None = None,
        return_times: str | None = None,
        deep_search: bool = False,
    ) -> bool:
        key = self.cache_key_for(
            origin=origin,
            arrival_id=arrival_id,
            outbound_date=outbound_date,
            return_date=return_date,
            adults=adults,
            nonstop_only=nonstop_only,
            max_stops=max_stops,
            outbound_times=outbound_times,
            return_times=return_times,
            deep_search=deep_search,
        )
        return self.cache.has_valid(key)

    async def search_window(
        self,
        *,
        city: str,
        origin: str,
        outbound_date: date,
        return_date: date,
        adults: int = 1,
        nonstop_only: bool = True,
        max_stops: int | None = None,
        outbound_times: str | None = None,
        return_times: str | None = None,
        arrival_id: str | None = None,
        jpy_to_krw_rate: float = 8.31,
        force_refresh: bool = False,
        mock: bool = False,
        max_price_krw: int | None = None,
        max_offers: int = 8,
        deep_search: bool = False,
        http_client: httpx.AsyncClient | None = None,
    ) -> tuple[FlightWindowResult, bool]:
        """Search round-trip flights for one date window.

        Returns `(FlightWindowResult, made_live_api_call)`.
        """
        nights = max(1, (return_date - outbound_date).days)
        norm_origin = normalize_origin_code(origin)
        arr_meta = resolve_arrival_meta(city, arrival_id)
        eff_arrival = arr_meta["arrival_id"]

        if mock:
            payload = _build_mock_google_flights_payload(
                origin=norm_origin,
                destination=arr_meta["primary_airport"],
                outbound_date=outbound_date,
                return_date=return_date,
                nonstop_only=nonstop_only,
            )
            res = parse_google_flights_payload(
                payload,
                city=city,
                origin=norm_origin,
                arrival_id=eff_arrival,
                outbound_date=outbound_date,
                return_date=return_date,
                adults=adults,
                nonstop_only=nonstop_only,
                jpy_to_krw_rate=jpy_to_krw_rate,
                from_cache=False,
                max_price_krw=max_price_krw,
                max_offers=max_offers,
                deep_search=deep_search,
            )
            return res, False

        if not self.settings.has_serpapi_key:
            links = build_flight_deeplinks(
                origin=norm_origin,
                city=city,
                outbound_date=outbound_date,
                return_date=return_date,
                adults=adults,
                nonstop_only=nonstop_only,
                arrival_id=eff_arrival,
            )
            return (
                FlightWindowResult(
                    outbound_date=outbound_date,
                    return_date=return_date,
                    nights=nights,
                    origin=norm_origin,
                    destination=eff_arrival,
                    status="skipped",
                    error_message="SERPAPI_API_KEY 미설정 (딥링크만 생성됨)",
                    deeplinks=links,
                ),
                False,
            )

        cache_key = self.cache_key_for(
            origin=norm_origin,
            arrival_id=eff_arrival,
            outbound_date=outbound_date,
            return_date=return_date,
            adults=adults,
            nonstop_only=nonstop_only,
            max_stops=max_stops,
            outbound_times=outbound_times,
            return_times=return_times,
            deep_search=deep_search,
        )
        cached_payload = None if force_refresh else self.cache.get(cache_key)
        from_cache = cached_payload is not None
        made_live_call = False

        if cached_payload is None:
            active_client = http_client or self._client
            owns_client = active_client is None
            client = active_client or httpx.AsyncClient(timeout=25.0)
            try:
                params = self.build_query_params(
                    origin=norm_origin,
                    arrival_id=eff_arrival,
                    outbound_date=outbound_date,
                    return_date=return_date,
                    adults=adults,
                    nonstop_only=nonstop_only,
                    max_stops=max_stops,
                    outbound_times=outbound_times,
                    return_times=return_times,
                    deep_search=deep_search,
                )
                resp = await client.get(SERPAPI_ENDPOINT, params=params)
                resp.raise_for_status()
                cached_payload = resp.json()
                made_live_call = True
                if isinstance(cached_payload, dict) and cached_payload.get("error"):
                    err_msg = str(cached_payload["error"])
                    # Google Flights returns an error string when no flights match filters
                    if "haven't returned any results" in err_msg.lower():
                        cached_payload = {"best_flights": [], "other_flights": []}
                    else:
                        raise RuntimeError(f"SerpApi Google Flights error: {err_msg}")
                self.cache.set(
                    cache_key,
                    "serpapi_google_flights_v1",
                    cached_payload,
                    ttl_seconds=self.settings.flight_cache_ttl_seconds,
                )
            finally:
                if owns_client:
                    await client.aclose()

        res = parse_google_flights_payload(
            cached_payload if isinstance(cached_payload, dict) else {},
            city=city,
            origin=norm_origin,
            arrival_id=eff_arrival,
            outbound_date=outbound_date,
            return_date=return_date,
            adults=adults,
            nonstop_only=nonstop_only,
            jpy_to_krw_rate=jpy_to_krw_rate,
            from_cache=from_cache,
            max_price_krw=max_price_krw,
            max_offers=max_offers,
            deep_search=deep_search,
        )
        return res, made_live_call

    def build_oneway_query_params(
        self,
        *,
        origin: str,
        arrival_id: str,
        flight_date: date,
        adults: int = 1,
        nonstop_only: bool = True,
        max_stops: int | None = None,
        outbound_times: str | None = None,
        currency: str = "KRW",
        deep_search: bool = False,
    ) -> dict[str, Any]:
        """Build SerpApi `google_flights` one-way (`type=2`) query parameters."""
        params: dict[str, Any] = {
            "engine": "google_flights",
            "departure_id": normalize_origin_code(origin),
            "arrival_id": normalize_origin_code(arrival_id),
            "outbound_date": flight_date.isoformat(),
            "type": 2,  # One way
            "adults": adults,
            "currency": currency,
            "hl": "ko",
            "gl": "kr",
        }
        if max_stops is not None:
            if max_stops == 0:
                params["stops"] = 1
            elif max_stops == 1:
                params["stops"] = 2
            elif max_stops == 2:
                params["stops"] = 3
        elif nonstop_only:
            params["stops"] = 1

        if outbound_times and outbound_times.strip():
            params["outbound_times"] = outbound_times.strip()
        if deep_search:
            params["deep_search"] = "true"

        api_key = self.settings.get_serpapi_key()
        if api_key:
            params["api_key"] = api_key
        return params

    def oneway_cache_key_for(
        self,
        *,
        origin: str,
        arrival_id: str,
        flight_date: date,
        adults: int = 1,
        nonstop_only: bool = True,
        max_stops: int | None = None,
        outbound_times: str | None = None,
        currency: str = "KRW",
        deep_search: bool = False,
    ) -> str:
        params = self.build_oneway_query_params(
            origin=origin,
            arrival_id=arrival_id,
            flight_date=flight_date,
            adults=adults,
            nonstop_only=nonstop_only,
            max_stops=max_stops,
            outbound_times=outbound_times,
            currency=currency,
            deep_search=deep_search,
        )
        return make_cache_key("serpapi_google_flights_oneway_v1", params)

    def has_cached_oneway(
        self,
        *,
        origin: str,
        arrival_id: str,
        flight_date: date,
        adults: int = 1,
        nonstop_only: bool = True,
        max_stops: int | None = None,
        outbound_times: str | None = None,
        deep_search: bool = False,
    ) -> bool:
        key = self.oneway_cache_key_for(
            origin=origin,
            arrival_id=arrival_id,
            flight_date=flight_date,
            adults=adults,
            nonstop_only=nonstop_only,
            max_stops=max_stops,
            outbound_times=outbound_times,
            deep_search=deep_search,
        )
        return self.cache.has_valid(key)

    async def search_oneway_day(
        self,
        *,
        direction: str,
        origin: str,
        arrival_id: str,
        flight_date: date,
        adults: int = 1,
        nonstop_only: bool = True,
        max_stops: int | None = None,
        outbound_times: str | None = None,
        jpy_to_krw_rate: float = 8.31,
        force_refresh: bool = False,
        mock: bool = False,
        max_offers: int = 5,
        deep_search: bool = False,
        http_client: httpx.AsyncClient | None = None,
    ) -> tuple[FlightMatrixDaySnapshot, bool]:
        """Search one-way flights for a single date & direction.

        Returns `(FlightMatrixDaySnapshot, made_live_api_call)`.
        """
        norm_origin = normalize_origin_code(origin)
        norm_dest = normalize_origin_code(arrival_id)

        if mock:
            payload = _build_mock_oneway_flights_payload(
                origin=norm_origin,
                destination=norm_dest,
                flight_date=flight_date,
                direction=direction,
                outbound_times=outbound_times,
            )
            snap = parse_oneway_flights_payload(
                payload,
                direction=direction,
                origin=norm_origin,
                destination=norm_dest,
                flight_date=flight_date,
                time_window=outbound_times,
                jpy_to_krw_rate=jpy_to_krw_rate,
                from_cache=False,
                max_offers=max_offers,
            )
            return snap, False

        if not self.settings.has_serpapi_key:
            return (
                FlightMatrixDaySnapshot(
                    flight_date=flight_date,
                    direction=direction,
                    origin=norm_origin,
                    destination=norm_dest,
                    time_window=outbound_times,
                    status="skipped",
                    error_message="SERPAPI_API_KEY 미설정",
                ),
                False,
            )

        cache_key = self.oneway_cache_key_for(
            origin=norm_origin,
            arrival_id=norm_dest,
            flight_date=flight_date,
            adults=adults,
            nonstop_only=nonstop_only,
            max_stops=max_stops,
            outbound_times=outbound_times,
            deep_search=deep_search,
        )
        cached_payload = None if force_refresh else self.cache.get(cache_key)
        from_cache = cached_payload is not None
        made_live_call = False

        if cached_payload is None:
            active_client = http_client or self._client
            owns_client = active_client is None
            client = active_client or httpx.AsyncClient(timeout=25.0)
            try:
                params = self.build_oneway_query_params(
                    origin=norm_origin,
                    arrival_id=norm_dest,
                    flight_date=flight_date,
                    adults=adults,
                    nonstop_only=nonstop_only,
                    max_stops=max_stops,
                    outbound_times=outbound_times,
                    deep_search=deep_search,
                )
                resp = await client.get(SERPAPI_ENDPOINT, params=params)
                resp.raise_for_status()
                cached_payload = resp.json()
                made_live_call = True
                if isinstance(cached_payload, dict) and cached_payload.get("error"):
                    err_msg = str(cached_payload["error"])
                    if "haven't returned any results" in err_msg.lower():
                        cached_payload = {"best_flights": [], "other_flights": []}
                    else:
                        raise RuntimeError(f"SerpApi Google Flights error: {err_msg}")
                self.cache.set(
                    cache_key,
                    "serpapi_google_flights_oneway_v1",
                    cached_payload,
                    ttl_seconds=self.settings.flight_cache_ttl_seconds,
                )
            finally:
                if owns_client:
                    await client.aclose()

        snap = parse_oneway_flights_payload(
            cached_payload if isinstance(cached_payload, dict) else {},
            direction=direction,
            origin=norm_origin,
            destination=norm_dest,
            flight_date=flight_date,
            time_window=outbound_times,
            jpy_to_krw_rate=jpy_to_krw_rate,
            from_cache=from_cache,
            max_offers=max_offers,
        )
        return snap, made_live_call


def parse_google_flights_payload(
    payload: dict[str, Any],
    *,
    city: str,
    origin: str,
    arrival_id: str,
    outbound_date: date,
    return_date: date,
    adults: int = 1,
    nonstop_only: bool = True,
    jpy_to_krw_rate: float = 8.31,
    from_cache: bool = False,
    max_price_krw: int | None = None,
    max_offers: int = 8,
    deep_search: bool = False,
) -> FlightWindowResult:
    """Pure parser converting SerpApi `google_flights` JSON into `FlightWindowResult`."""
    nights = max(1, (return_date - outbound_date).days)
    meta = payload.get("search_metadata") or {}
    direct_url = meta.get("google_flights_url")

    deeplinks = build_flight_deeplinks(
        origin=origin,
        city=city,
        outbound_date=outbound_date,
        return_date=return_date,
        adults=adults,
        nonstop_only=nonstop_only,
        arrival_id=arrival_id,
        google_flights_direct_url=str(direct_url) if direct_url else None,
    )

    offers: list[FlightOffer] = []
    for bucket_name, is_best in (("best_flights", True), ("other_flights", False)):
        for item in payload.get(bucket_name) or []:
            if not isinstance(item, dict):
                continue
            raw_price = item.get("price")
            if raw_price is None:
                continue
            try:
                price_krw = int(round(float(raw_price)))
            except (TypeError, ValueError):
                continue
            if price_krw <= 0:
                continue
            if max_price_krw is not None and price_krw > max_price_krw:
                continue

            legs: list[FlightLeg] = []
            airlines: list[str] = []
            for seg in item.get("flights") or []:
                if not isinstance(seg, dict):
                    continue
                dep = seg.get("departure_airport") or {}
                arr = seg.get("arrival_airport") or {}
                airline = str(seg.get("airline") or "").strip()
                if airline and airline not in airlines:
                    airlines.append(airline)
                legs.append(
                    FlightLeg(
                        departure_airport_id=str(dep.get("id") or ""),
                        departure_airport_name=str(dep.get("name") or ""),
                        departure_time=str(dep.get("time") or ""),
                        arrival_airport_id=str(arr.get("id") or ""),
                        arrival_airport_name=str(arr.get("name") or ""),
                        arrival_time=str(arr.get("time") or ""),
                        airline=airline,
                        flight_number=str(seg.get("flight_number") or ""),
                        duration_min=(
                            int(seg["duration"])
                            if seg.get("duration") is not None
                            else None
                        ),
                    )
                )

            layovers = item.get("layovers") or []
            stops = len(layovers) if isinstance(layovers, list) else max(0, len(legs) - 1)
            total_dur = (
                int(item["total_duration"])
                if item.get("total_duration") is not None
                else None
            )
            extensions = [str(e) for e in (item.get("extensions") or []) if str(e).strip()][:4]

            offers.append(
                FlightOffer(
                    outbound_date=outbound_date,
                    return_date=return_date,
                    origin=origin,
                    destination=arrival_id,
                    price_krw=price_krw,
                    price_jpy=int(round(price_krw / max(jpy_to_krw_rate, 0.1))),
                    airlines=airlines,
                    stops=stops,
                    total_duration_min=total_dur,
                    is_best_flight=is_best,
                    legs=legs,
                    extensions=extensions,
                    booking_url=str(direct_url) if direct_url else deeplinks[0].url,
                    from_cache=from_cache,
                    ticketing_type="google_roundtrip",
                    deep_search=deep_search,
                    departure_token=(
                        str(item["departure_token"])
                        if item.get("departure_token")
                        else None
                    ),
                )
            )

    offers.sort(key=lambda o: (o.price_krw, o.stops, o.total_duration_min or 9999))
    offers = offers[:max_offers]

    insights_raw = payload.get("price_insights")
    insights: FlightPriceInsights | None = None
    if isinstance(insights_raw, dict):
        typ = insights_raw.get("typical_price_range") or []
        insights = FlightPriceInsights(
            lowest_price_krw=(
                int(insights_raw["lowest_price"])
                if insights_raw.get("lowest_price") is not None
                else None
            ),
            price_level=insights_raw.get("price_level"),
            typical_low_krw=int(typ[0]) if len(typ) >= 1 else None,
            typical_high_krw=int(typ[1]) if len(typ) >= 2 else None,
        )

    cheapest = offers[0] if offers else None
    lowest_krw = (
        cheapest.price_krw
        if cheapest
        else (insights.lowest_price_krw if insights else None)
    )
    lowest_jpy = (
        int(round(lowest_krw / max(jpy_to_krw_rate, 0.1)))
        if lowest_krw is not None
        else None
    )

    return FlightWindowResult(
        outbound_date=outbound_date,
        return_date=return_date,
        nights=nights,
        origin=origin,
        destination=arrival_id,
        status="ok",
        from_cache=from_cache,
        lowest_price_krw=lowest_krw,
        lowest_price_jpy=lowest_jpy,
        cheapest_offer=cheapest,
        offers=offers,
        price_insights=insights,
        deeplinks=deeplinks,
    )


def _build_mock_google_flights_payload(
    *,
    origin: str,
    destination: str,
    outbound_date: date,
    return_date: date,
    nonstop_only: bool,
) -> dict[str, Any]:
    """Deterministic mock Google Flights payload reflecting weekday/weekend price shifts."""
    base = 245000
    # Friday/Saturday departures or Sunday/Monday returns cost slightly more
    if outbound_date.weekday() in (4, 5):
        base += 42000
    if return_date.weekday() in (6, 0):
        base += 28000
    # Slight deterministic variation by day-of-month
    base += (outbound_date.day % 4) * 9000

    primary_origin = origin.split(",")[0]
    best = [
        {
            "flights": [
                {
                    "departure_airport": {
                        "id": primary_origin,
                        "name": "Incheon International Airport",
                        "time": f"{outbound_date.isoformat()} 08:30",
                    },
                    "arrival_airport": {
                        "id": destination,
                        "name": f"{destination} Airport",
                        "time": f"{outbound_date.isoformat()} 11:05",
                    },
                    "duration": 155,
                    "airline": "Zipair Tokyo",
                    "flight_number": "ZG 42",
                }
            ],
            "total_duration": 155,
            "price": base,
            "type": "Round trip",
            "extensions": ["Carry-on included (7kg)"],
        },
        {
            "flights": [
                {
                    "departure_airport": {
                        "id": primary_origin,
                        "name": "Incheon International Airport",
                        "time": f"{outbound_date.isoformat()} 10:15",
                    },
                    "arrival_airport": {
                        "id": destination,
                        "name": f"{destination} Airport",
                        "time": f"{outbound_date.isoformat()} 12:45",
                    },
                    "duration": 150,
                    "airline": "Jeju Air",
                    "flight_number": "7C 1102",
                }
            ],
            "total_duration": 150,
            "price": base + 24000,
            "type": "Round trip",
            "extensions": ["15kg checked bag option"],
        },
    ]
    other = []
    if not nonstop_only:
        other.append(
            {
                "flights": [
                    {
                        "departure_airport": {
                            "id": primary_origin,
                            "name": "Incheon",
                            "time": f"{outbound_date.isoformat()} 07:10",
                        },
                        "arrival_airport": {
                            "id": "KIX",
                            "name": "Kansai",
                            "time": f"{outbound_date.isoformat()} 09:00",
                        },
                        "duration": 110,
                        "airline": "Peach",
                        "flight_number": "MM 702",
                    },
                    {
                        "departure_airport": {
                            "id": "KIX",
                            "name": "Kansai",
                            "time": f"{outbound_date.isoformat()} 11:20",
                        },
                        "arrival_airport": {
                            "id": destination,
                            "name": destination,
                            "time": f"{outbound_date.isoformat()} 12:45",
                        },
                        "duration": 85,
                        "airline": "Peach",
                        "flight_number": "MM 315",
                    },
                ],
                "layovers": [{"id": "KIX", "duration": 140}],
                "total_duration": 335,
                "price": base - 15000,
                "type": "Round trip",
            }
        )
    return {
        "best_flights": best,
        "other_flights": other,
        "price_insights": {
            "lowest_price": base,
            "price_level": "low" if base <= 275000 else "typical",
            "typical_price_range": [250000, 390000],
        },
    }


def _extract_hhmm(time_str: str) -> str:
    """Normalize `'YYYY-MM-DD HH:MM'` -> `'HH:MM'` for compact storage."""
    s = (time_str or "").strip()
    if " " in s:
        return s.split(" ", 1)[1][:5]
    return s[:5]


def _parse_dep_hour(time_str: str) -> int | None:
    hhmm = _extract_hhmm(time_str)
    if ":" not in hhmm:
        return None
    try:
        return int(hhmm.split(":", 1)[0])
    except ValueError:
        return None


def _matches_time_window(time_str: str, time_window: str | None) -> bool:
    """Check whether a departure time string falls inside SerpApi `'start,end'` hour bounds."""
    if not time_window or not time_window.strip():
        return True
    parts = [p.strip() for p in time_window.split(",") if p.strip()]
    if len(parts) < 2:
        return True
    try:
        start_h, end_h = int(parts[0]), int(parts[1])
    except ValueError:
        return True
    dep_h = _parse_dep_hour(time_str)
    if dep_h is None:
        return True
    return start_h <= dep_h <= end_h


def parse_oneway_flights_payload(
    payload: dict[str, Any],
    *,
    direction: str,
    origin: str,
    destination: str,
    flight_date: date,
    time_window: str | None = None,
    jpy_to_krw_rate: float = 8.31,
    from_cache: bool = False,
    max_offers: int = 5,
) -> FlightMatrixDaySnapshot:
    """Parse SerpApi `google_flights` one-way (`type=2`) payload into compact day snapshot."""
    raw_groups: list[dict[str, Any]] = []
    for bucket in ("best_flights", "other_flights"):
        items = payload.get(bucket) or []
        if isinstance(items, list):
            for entry in items:
                if isinstance(entry, dict):
                    raw_groups.append(entry)

    legs_out: list[CompactOneWayLeg] = []
    seen_keys: set[tuple[str, str, int]] = set()
    for entry in raw_groups:
        price_raw = entry.get("price")
        if price_raw is None:
            continue
        try:
            price_krw = int(round(float(price_raw)))
        except (TypeError, ValueError):
            continue
        if price_krw <= 0:
            continue

        raw_legs = entry.get("flights") or []
        if not isinstance(raw_legs, list) or not raw_legs:
            continue
        first_leg = raw_legs[0] if isinstance(raw_legs[0], dict) else {}
        last_leg = raw_legs[-1] if isinstance(raw_legs[-1], dict) else first_leg
        dep_info = first_leg.get("departure_airport") or {}
        arr_info = last_leg.get("arrival_airport") or {}

        dep_time_raw = str(dep_info.get("time") or "")
        arr_time_raw = str(arr_info.get("time") or "")
        if not _matches_time_window(dep_time_raw, time_window):
            continue

        airline = str(first_leg.get("airline") or "Unknown")
        flight_no = str(first_leg.get("flight_number") or "") or None
        dep_ap = str(dep_info.get("id") or origin.split(",")[0])
        arr_ap = str(arr_info.get("id") or destination.split(",")[0])
        dep_hhmm = _extract_hhmm(dep_time_raw)
        arr_hhmm = _extract_hhmm(arr_time_raw)
        dedup_key = (flight_no or airline, dep_hhmm, price_krw)
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)

        stops = max(0, len(raw_legs) - 1)
        dur = entry.get("total_duration")
        dur_int = int(dur) if isinstance(dur, (int, float)) else None
        price_jpy = int(round(price_krw / jpy_to_krw_rate)) if jpy_to_krw_rate > 0 else 0

        legs_out.append(
            CompactOneWayLeg(
                flight_date=flight_date,
                airline=airline,
                flight_number=flight_no,
                dep_airport=dep_ap,
                arr_airport=arr_ap,
                dep_time=dep_hhmm,
                arr_time=arr_hhmm,
                duration_min=dur_int,
                stops=stops,
                price_krw=price_krw,
                price_jpy=price_jpy,
            )
        )

    legs_out.sort(key=lambda o: (o.price_krw, o.stops, o.duration_min or 9999))
    trimmed = legs_out[: max(1, max_offers)]
    lowest = trimmed[0].price_krw if trimmed else None
    status = "cached" if from_cache else ("ok" if trimmed else "empty")

    return FlightMatrixDaySnapshot(
        flight_date=flight_date,
        direction=direction,
        origin=origin,
        destination=destination,
        time_window=time_window,
        status=status,
        lowest_price_krw=lowest,
        offers=trimmed,
    )


def _build_mock_oneway_flights_payload(
    *,
    origin: str,
    destination: str,
    flight_date: date,
    direction: str,
    outbound_times: str | None = None,
) -> dict[str, Any]:
    """Deterministic mock one-way Google Flights payload for unit tests."""
    p_orig = origin.split(",")[0]
    p_dest = destination.split(",")[0]
    base = 175000 if direction == "outbound" else 185000
    if flight_date.weekday() in (4, 5, 6):
        base += 28000
    base += (flight_date.day % 4) * 7000

    # Include both morning & afternoon flights so client-side time-window filtering is testable
    if direction == "outbound":
        candidates = [
            ("Air Seoul", "RS 247", "08:10", "10:25", 135, base),
            ("Jeju Air", "7C 1187", "08:35", "11:05", 150, base + 12000),
            ("Air Premia", "YP 731", "08:45", "11:20", 155, base + 19000),
            ("T'way Air", "TW 215", "15:30", "17:55", 145, base - 15000),
        ]
    else:
        candidates = [
            ("Air Seoul", "RS 248", "08:50", "11:25", 155, base - 20000),
            ("Jeju Air", "7C 1188", "13:15", "15:55", 160, base),
            ("Air Seoul", "RS 260", "14:40", "17:15", 155, base + 9000),
            ("Air Premia", "YP 732", "16:10", "18:50", 160, base + 18000),
        ]

    best = []
    for airline, fno, dep_t, arr_t, dur, price in candidates:
        best.append(
            {
                "flights": [
                    {
                        "departure_airport": {
                            "id": p_orig,
                            "time": f"{flight_date.isoformat()} {dep_t}",
                        },
                        "arrival_airport": {
                            "id": p_dest,
                            "time": f"{flight_date.isoformat()} {arr_t}",
                        },
                        "duration": dur,
                        "airline": airline,
                        "flight_number": fno,
                    }
                ],
                "total_duration": dur,
                "price": price,
                "type": "One way",
            }
        )
    return {"best_flights": best, "other_flights": []}
