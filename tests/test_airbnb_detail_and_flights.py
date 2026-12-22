"""Unit & integration tests for Airbnb detail inspection, Google Flights adapter, and Trip Window Optimizer."""

from __future__ import annotations

from datetime import date
import json
from pathlib import Path

import httpx
import pytest

from core.cache.sqlite_cache import SQLiteCache
from core.config import AppSettings
from core.models.offer import BathroomStatus
from core.providers.airbnb_browser import (
    build_airbnb_room_url,
    extract_airbnb_detail_from_html,
)
from core.providers.serpapi_flights import (
    SerpApiFlightsProvider,
    build_flight_deeplinks,
    parse_google_flights_payload,
)
from core.services.search_service import StaySearchService
from core.services.trip_service import TripPlannerService
from interfaces import mcp_server


def test_extract_airbnb_detail_korean_entire_home_and_reviews() -> None:
    deferred = {
        "reviews": [
            {
                "comments": "위치가 정말 좋고 신주쿠역에서 걸어서 6분이라 이동이 너무 편했습니다. 욕실도 깨끗해요."
            },
            {
                "comments": "방이 깔끔하고 전용 욕실 수압이 좋아서 6박 동안 쾌적하게 머물렀습니다."
            },
        ]
    }
    html = (
        "<html><head>"
        '<meta property="og:title" content="신주쿠역 도보 6분 모던 원룸">'
        "</head><body>"
        "<h1>신주쿠역 도보 6분 모던 원룸</h1>"
        "<div>신주쿠구, 도쿄, 일본</div>"
        "<div>도쿄의 임대 호실 전체 · 최대 인원 2명 · 침실 1개 · 침대 1개 · 욕실 1개</div>"
        "<div>호스트: Kenji</div><div>슈퍼호스트</div><div>게스트 선호</div>"
        "<div>평점 4.86점(5점 만점), 후기 77개</div>"
        "<div>객실 내 전용 욕실과 세탁기가 구비되어 있습니다. 신주쿠역 도보 6분, 히가시신주쿠역 도보 4분 거리입니다.</div>"
        "<div>총액 ₩252,800, 원래 요금 ₩290,000</div>"
        '{"lat": 35.6951, "lng": 139.7052}'
        f'<script id="data-deferred-state-0">{json.dumps(deferred, ensure_ascii=False)}</script>'
        "</body></html>"
    )
    ci = date(2027, 1, 4)
    co = date(2027, 1, 10)
    detail = extract_airbnb_detail_from_html(
        html,
        room_id="974945404048276691",
        url=build_airbnb_room_url("974945404048276691", ci, co, 1),
        checkin=ci,
        checkout=co,
        jpy_to_krw_rate=8.3226,
    )
    assert detail.status == "ok"
    assert detail.title == "신주쿠역 도보 6분 모던 원룸"
    assert detail.is_entire_home is True
    assert detail.bathroom_status == BathroomStatus.CONFIRMED_PRIVATE
    assert detail.nearest_station_name == "히가시신주쿠역"
    assert detail.nearest_station_walk_min == 4
    assert detail.location_area == "신주쿠구, 도쿄, 일본"
    assert detail.lat == pytest.approx(35.6951)
    assert detail.lon == pytest.approx(139.7052)
    assert detail.host_name == "Kenji"
    assert detail.is_superhost is True
    assert detail.is_guest_favorite is True
    assert detail.rating_5 == 4.86
    assert detail.rating_10 == 9.72
    assert detail.review_count == 77
    assert len(detail.review_highlights) == 2
    assert detail.total_price_krw is not None
    assert abs(detail.total_price_krw - 252800) <= 10


def test_extract_airbnb_detail_detects_shared_bath_and_japanese_station() -> None:
    html = (
        "<html><body>"
        "<h1>Cozy Private Room near Okubo</h1>"
        "<div>개인실 · 침실 1개 · 공용 욕실 1개</div>"
        "<div>大久保駅から徒歩3分。5 min walk to Shin-Okubo Station.</div>"
        "<div>Hosted by Hana</div>"
        "<div>4.65 (42)</div>"
        "<div>¥24,000 total</div>"
        "</body></html>"
    )
    detail = extract_airbnb_detail_from_html(
        html,
        room_id="123456",
        url="https://www.airbnb.co.kr/rooms/123456",
        checkin=date(2027, 1, 4),
        checkout=date(2027, 1, 10),
        jpy_to_krw_rate=9.0,
    )
    assert detail.is_entire_home is False
    assert detail.bathroom_status == BathroomStatus.SHARED_EXCLUDED
    assert detail.nearest_station_walk_min == 3
    assert detail.nearest_station_name == "大久保駅"
    assert detail.host_name == "Hana"
    assert detail.total_price_jpy == 24000
    assert detail.per_night_jpy == 4000


def test_build_flight_deeplinks_four_platforms() -> None:
    links = build_flight_deeplinks(
        origin="ICN,GMP",
        city="tokyo",
        outbound_date=date(2027, 1, 4),
        return_date=date(2027, 1, 10),
        adults=1,
        nonstop_only=True,
    )
    platforms = [l.platform for l in links]
    assert platforms == ["google_flights", "naver_flights", "skyscanner", "trip_com", "zipair"]
    naver = next(l for l in links if l.platform == "naver_flights")
    assert "SEL-TYO-20270104/TYO-SEL-20270110" in naver.url
    assert "isDirect=true" in naver.url
    sky = next(l for l in links if l.platform == "skyscanner")
    assert "/sela/tyoa/270104/270110/" in sky.url


def test_parse_google_flights_payload_sorts_and_extracts_insights() -> None:
    payload = {
        "search_metadata": {
            "google_flights_url": "https://www.google.com/travel/flights?tfs=TEST"
        },
        "best_flights": [
            {
                "flights": [
                    {
                        "departure_airport": {"id": "ICN", "name": "Incheon", "time": "2027-01-04 09:00"},
                        "arrival_airport": {"id": "NRT", "name": "Narita", "time": "2027-01-04 11:30"},
                        "duration": 150,
                        "airline": "Korean Air",
                        "flight_number": "KE 703",
                    }
                ],
                "total_duration": 150,
                "price": 340000,
            }
        ],
        "other_flights": [
            {
                "flights": [
                    {
                        "departure_airport": {"id": "ICN", "name": "Incheon", "time": "2027-01-04 07:30"},
                        "arrival_airport": {"id": "NRT", "name": "Narita", "time": "2027-01-04 10:00"},
                        "duration": 150,
                        "airline": "Zipair",
                        "flight_number": "ZG 42",
                    }
                ],
                "total_duration": 150,
                "price": 235000,
            }
        ],
        "price_insights": {
            "lowest_price": 235000,
            "price_level": "low",
            "typical_price_range": [240000, 380000],
        },
    }
    res = parse_google_flights_payload(
        payload,
        city="tokyo",
        origin="ICN",
        arrival_id="NRT,HND",
        outbound_date=date(2027, 1, 4),
        return_date=date(2027, 1, 10),
        jpy_to_krw_rate=8.5,
    )
    assert res.status == "ok"
    assert res.lowest_price_krw == 235000
    assert res.cheapest_offer is not None
    assert res.cheapest_offer.airlines == ["Zipair"]
    assert res.cheapest_offer.stops == 0
    assert res.price_insights is not None
    assert res.price_insights.price_level == "low"
    assert res.deeplinks[0].url == "https://www.google.com/travel/flights?tfs=TEST"


async def test_serpapi_flights_provider_caches_and_reuses_sqlite(tmp_path: Path) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert request.url.params["engine"] == "google_flights"
        assert request.url.params["departure_id"] == "ICN"
        assert request.url.params["arrival_id"] == "NRT,HND"
        return httpx.Response(
            200,
            json={
                "best_flights": [
                    {
                        "flights": [
                            {
                                "departure_airport": {"id": "ICN", "time": "2027-01-04 08:00"},
                                "arrival_airport": {"id": "NRT", "time": "2027-01-04 10:30"},
                                "duration": 150,
                                "airline": "T'way Air",
                                "flight_number": "TW 201",
                            }
                        ],
                        "total_duration": 150,
                        "price": 258000,
                    }
                ]
            },
        )

    transport = httpx.MockTransport(handler)
    settings = AppSettings(
        SERPAPI_API_KEY="secret-test-key",
        STAYFINDER_CACHE_DB_PATH=tmp_path / "cache.db",
    )
    cache = SQLiteCache(settings.cache_db_path)
    async with httpx.AsyncClient(transport=transport) as client:
        provider = SerpApiFlightsProvider(settings, cache, http_client=client)
        r1, live1 = await provider.search_window(
            city="tokyo",
            origin="ICN",
            outbound_date=date(2027, 1, 4),
            return_date=date(2027, 1, 10),
        )
        r2, live2 = await provider.search_window(
            city="tokyo",
            origin="ICN",
            outbound_date=date(2027, 1, 4),
            return_date=date(2027, 1, 10),
        )
    assert calls == 1
    assert live1 is True and r1.from_cache is False
    assert live2 is False and r2.from_cache is True
    assert r2.lowest_price_krw == 258000


async def test_trip_planner_compare_windows_dry_run_and_mock(tmp_path: Path) -> None:
    settings = AppSettings(
        SERPAPI_API_KEY="secret-test-key",
        STAYFINDER_CACHE_DB_PATH=tmp_path / "trip.db",
    )
    cache = SQLiteCache(settings.cache_db_path)
    stay_service = StaySearchService(settings=settings, cache=cache)
    planner = TripPlannerService(settings=settings, cache=cache, stay_service=stay_service)

    dry = await planner.compare_trip_windows(
        city="tokyo",
        origin="ICN",
        range_start=date(2027, 1, 4),
        range_end=date(2027, 1, 12),
        nights=6,
        dry_run=True,
        mock=False,
    )
    assert dry.dry_run is True
    assert dry.total_windows == 3
    assert dry.flight_serpapi_calls_needed == 3
    assert dry.hotel_serpapi_calls_needed == 3
    assert dry.total_serpapi_calls_needed == 6
    assert dry.serpapi_calls_made == 0

    live_mock = await planner.compare_trip_windows(
        city="tokyo",
        origin="ICN",
        range_start=date(2027, 1, 4),
        range_end=date(2027, 1, 12),
        nights=6,
        dry_run=False,
        mock=True,
    )
    assert live_mock.total_windows == 3
    assert live_mock.best_window_label is not None
    assert live_mock.windows[0].combined_total_krw is not None
    assert live_mock.windows[0].delta_from_cheapest_krw == 0
    # Sorted ascending by combined total
    totals = [w.combined_total_krw for w in live_mock.windows if w.combined_total_krw is not None]
    assert totals == sorted(totals)


async def test_mcp_new_tools_smoke() -> None:
    f_res = await mcp_server.search_flights(
        city="tokyo",
        origin="ICN",
        range_start="2027-01-04",
        range_end="2027-01-12",
        nights=6,
        dry_run=False,
        mock=True,
    )
    assert len(f_res["windows"]) == 3
    assert f_res["windows"][0]["lowest_price_krw"] is not None

    t_res = await mcp_server.compare_trip_windows(
        city="tokyo",
        origin="ICN",
        range_start="2027-01-04",
        range_end="2027-01-12",
        nights=6,
        dry_run=False,
        mock=True,
    )
    assert len(t_res["windows"]) == 3
    assert t_res["windows"][0]["combined_total_krw"] is not None

    with pytest.raises(ValueError):
        await mcp_server.inspect_airbnb_listings(room_ids=[], checkin="2027-01-04", checkout="2027-01-10")


async def test_mcp_compact_responses_dramatically_reduce_payload_size() -> None:
    compact_stays = await mcp_server.search_stays(mock=True)
    verbose_stays = await mcp_server.search_stays(mock=True, include_markdown=True, verbose=True)
    assert len(json.dumps(compact_stays, ensure_ascii=False)) < len(json.dumps(verbose_stays, ensure_ascii=False)) * 0.25

    compact_trip = await mcp_server.compare_trip_windows(
        range_start="2027-01-04", range_end="2027-01-12", nights=6, dry_run=False, mock=True
    )
    verbose_trip = await mcp_server.compare_trip_windows(
        range_start="2027-01-04", range_end="2027-01-12", nights=6, dry_run=False, mock=True, verbose=True
    )
    assert len(json.dumps(compact_trip, ensure_ascii=False)) < len(json.dumps(verbose_trip, ensure_ascii=False)) * 0.5
    # Best window includes deeplinks, non-best windows omit them by default
    assert "flight_deeplinks" in compact_trip["windows"][0]
    assert "flight_deeplinks" not in compact_trip["windows"][1]
