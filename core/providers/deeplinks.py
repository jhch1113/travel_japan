"""Filtered search deeplink generator for all 6 platforms (works in both public_api & local_personal modes)."""

from __future__ import annotations

from urllib.parse import urlencode

from core.models.query import CITY_DEFAULTS, DateStay, PlatformId, SearchQuery
from core.models.result import PlatformDeeplink


RAKUTEN_GLOBAL_CITY_PATHS: dict[str, str] = {
    "tokyo": "cnt_japan/sub_tokyo",
    "osaka": "cnt_japan/sub_osaka",
    "kyoto": "cnt_japan/sub_kyoto",
    "fukuoka": "cnt_japan/sub_fukuoka",
    "sapporo": "cnt_japan/sub_hokkaido/cty_sapporo_city",
    "okinawa": "cnt_japan/sub_okinawa",
    "nagoya": "cnt_japan/sub_aichi",
}


def build_rakuten_global_search_url(
    city: str,
    checkin_yyyymmdd: str,
    checkout_yyyymmdd: str,
    *,
    adults: int = 1,
    rooms: int = 1,
    sort_key: str = "price_low_to_high",
    locale_path: str = "kor/ko-kr",
) -> str:
    """Build a working Korean/global Rakuten Travel search URL (accessible without JP API geo-lock)."""
    city_key = city.strip().lower()
    path_id = RAKUTEN_GLOBAL_CITY_PATHS.get(city_key, "cnt_japan/sub_tokyo")
    params_dict = {
        "startServiceDate": checkin_yyyymmdd,
        "endServiceDate": checkout_yyyymmdd,
        "numberOfAdults_1": str(adults),
        "numberOfUnits": str(rooms),
        "sortKey": sort_key,
    }
    return f"https://travel.rakuten.com/{locale_path}/hotel_list/{path_id}/?{urlencode(params_dict)}"


AIRBNB_QUERY_NAMES: dict[str, str] = {
    "tokyo": "Tokyo--Japan",
    "osaka": "Osaka--Japan",
    "kyoto": "Kyoto--Japan",
    "fukuoka": "Fukuoka--Japan",
    "sapporo": "Sapporo--Hokkaido--Japan",
}


def build_platform_deeplink(
    provider: PlatformId,
    query: SearchQuery,
    stay: DateStay,
) -> PlatformDeeplink:
    """Construct a deterministic search URL pre-populated with dates, 1+ adults, and private room/bath filters."""
    city_key = query.location.city.lower()
    city_meta = CITY_DEFAULTS.get(city_key, {"display_en": query.location.city.title(), "display_ja": query.location.city})
    city_en = str(city_meta.get("display_en", query.location.city.title()))
    adults = query.room.adults
    ci = stay.checkin.isoformat()
    co = stay.checkout.isoformat()

    if provider == PlatformId.AIRBNB:
        place_slug = AIRBNB_QUERY_NAMES.get(city_key, f"{city_en}--Japan")
        params: list[tuple[str, str]] = [
            ("checkin", ci),
            ("checkout", co),
            ("adults", str(adults)),
            ("room_types[]", "Entire home/apt"),
            ("min_bathrooms", "1"),
            ("currency", "JPY"),
            ("price_filter_input_type", "2"),  # Display total price before taxes/with fees
        ]
        url = f"https://www.airbnb.com/s/{place_slug}/homes?{urlencode(params)}"
        summary = "집 전체(Entire home/apt) + 욕실 1개 이상 + 총액 표시(JPY)"

    elif provider == PlatformId.BOOKING:
        # nflt: privacy_type=3 (Entire place) / roomfacility=38 (Private bathroom), ht_id=204 (Hotels)
        nflt_parts = []
        if query.room.private_bathroom_only:
            nflt_parts.append("roomfacility=38")  # Private bathroom
        params_dict = {
            "ss": f"{city_en}, Japan",
            "checkin": ci,
            "checkout": co,
            "group_adults": str(adults),
            "no_rooms": "1",
            "selected_currency": "JPY",
            "order": "price",
        }
        if nflt_parts:
            params_dict["nflt"] = ";".join(nflt_parts)
        url = f"https://www.booking.com/searchresults.html?{urlencode(params_dict)}"
        summary = "전용 욕실(roomfacility=38) + 최저가순 정렬(JPY)"

    elif provider == PlatformId.AGODA:
        params_dict = {
            "textToSearch": f"{city_en} Japan",
            "checkIn": ci,
            "checkOut": co,
            "rooms": "1",
            "adults": str(adults),
            "currencyCode": "JPY",
            "sort": "priceLowToHigh",
        }
        url = f"https://www.agoda.com/search?{urlencode(params_dict)}"
        summary = f"성인 {adults}명 1실 + 최저가순 정렬(JPY)"

    elif provider == PlatformId.HOTELS:
        params_dict = {
            "destination": f"{city_en}, Japan",
            "startDate": ci,
            "endDate": co,
            "d1": ci,
            "d2": co,
            "adults": str(adults),
            "rooms": "1",
            "sort": "PRICE_LOW_TO_HIGH",
            "currency": "JPY",
        }
        url = f"https://jp.hotels.com/Hotel-Search?{urlencode(params_dict)}"
        summary = f"성인 {adults}명 1실 + 총액 최저가순 정렬(JPY)"

    elif provider == PlatformId.SUMYCA:
        url = "https://stay.sumyca.com/"
        summary = (
            f"Sumyca Stay 직판 맨션·단기숙소 "
            f"(브라우저에서 {city_en} · {ci}~{co} · 성인 {adults}명 직접 입력; 청소비·최소박수 확인)"
        )

    else:  # PlatformId.RAKUTEN
        url = build_rakuten_global_search_url(
            city_key,
            stay.checkin.strftime("%Y%m%d"),
            stay.checkout.strftime("%Y%m%d"),
            adults=adults,
            rooms=1,
            sort_key="price_low_to_high",
        )
        summary = f"라쿠텐 트래블(글로벌/한국어) 성인 {adults}명 1실 + 낮은 가격순(KRW)"

    return PlatformDeeplink(
        provider=provider,
        checkin=stay.checkin,
        checkout=stay.checkout,
        adults=adults,
        city=city_key,
        url=url,
        applied_filters_summary=summary,
    )


def build_all_platform_deeplinks(
    query: SearchQuery,
    stays: list[DateStay],
) -> list[PlatformDeeplink]:
    """Generate filtered search URLs across all 6 target platforms for the given stay intervals."""
    links: list[PlatformDeeplink] = []
    for stay in stays:
        for provider in (
            PlatformId.RAKUTEN,
            PlatformId.BOOKING,
            PlatformId.AGODA,
            PlatformId.HOTELS,
            PlatformId.AIRBNB,
            PlatformId.SUMYCA,
        ):
            links.append(build_platform_deeplink(provider, query, stay))
    return links
