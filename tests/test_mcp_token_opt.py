"""Regression tests for MCP token-efficiency & logic optimizations."""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timezone
from pathlib import Path

from core.cache.sqlite_cache import SQLiteCache
from core.config import AppSettings
from core.models.flight import (
    CompactOneWayLeg,
    FlightMatrixDaySnapshot,
    FlightMatrixPair,
    FlightMatrixSnapshot,
)
from core.models.offer import (
    BathroomStatus,
    LoginContext,
    PlatformOffer,
    PriceBreakdown,
)
from core.models.query import PlatformId
from core.services.flight_matrix_service import FlightMatrixService
from core.services.trip_service import TripPlannerService
from interfaces import mcp_server


def _make_rakuten_offer(
    *,
    ext_id: str,
    name: str,
    area_name: str,
    station: str,
    total_krw: int,
    nights: int = 5,
    from_cache: bool = True,
) -> PlatformOffer:
    fx = 8.3
    total_jpy = int(round(total_krw / fx))
    return PlatformOffer(
        provider=PlatformId.RAKUTEN,
        external_id=ext_id,
        checkin=date(2027, 1, 3),
        checkout=date(2027, 1, 8),
        nights=nights,
        raw_name=name,
        normalized_name_key=name.lower(),
        is_private_room=True,
        bathroom_status=BathroomStatus.CONFIRMED_PRIVATE,
        area_name=area_name,
        parsed_station_name=station,
        parsed_station_walk_minutes=5,
        rating=8.1,
        review_count=42,
        price=PriceBreakdown(
            currency="KRW",
            total_price_jpy=total_jpy,
            per_night_jpy=total_jpy // nights,
            total_price_krw=total_krw,
            per_night_krw=total_krw // nights,
            exchange_rate_jpy_to_krw=fx,
            price_basis_label="mock",
        ),
        login_context=LoginContext.PERSONAL_BROWSER_SEARCH,
        deeplink_url=f"https://travel.rakuten.com/kor/ko-kr/hotel/{ext_id}/",
        fetched_at=datetime.now(timezone.utc),
        from_cache=from_cache,
    )


async def test_search_rakuten_global_area_filters_and_compact_hoisting(monkeypatch) -> None:
    sample_offers = [
        _make_rakuten_offer(
            ext_id="1",
            name="아파호텔 하치오지 에키키타",
            area_name="hachioji city",
            station="하치오지역",
            total_krw=139000,
        ),
        _make_rakuten_offer(
            ext_id="2",
            name="호텔 사이타마 우라와",
            area_name="saitama",
            station="우라와역",
            total_krw=150000,
        ),
        _make_rakuten_offer(
            ext_id="3",
            name="아파호텔 도쿄 이타바시",
            area_name="itabashi",
            station="이타바시역",
            total_krw=239000,
        ),
        _make_rakuten_offer(
            ext_id="4",
            name="신주쿠 비즈니스 인",
            area_name="shinjuku",
            station="신주쿠역",
            total_krw=260000,
        ),
    ]

    async def _fake_search(self, query, stay, *, max_pages=3, force_refresh=False):
        return sample_offers

    monkeypatch.setattr(
        mcp_server.RakutenGlobalBrowserProvider, "search", _fake_search
    )

    # exclude_suburbs drops Hachioji & Saitama, compact hoists bath_filter & from_cache
    res = await mcp_server.search_rakuten_global(
        city="tokyo",
        checkin="2027-01-03",
        checkout="2027-01-08",
        exclude_suburbs=True,
        confirmed_private_only=True,
        use_live_fx=False,
        verbose=False,
    )
    assert res["raw_count"] == 4
    assert res["filtered_count"] == 2
    assert res["bath_filter"] == "confirmed_private"
    assert res["from_cache"] is True
    assert [s["name"] for s in res["stays"]] == [
        "아파호텔 도쿄 이타바시",
        "신주쿠 비즈니스 인",
    ]
    for stay in res["stays"]:
        assert "bath" not in stay
        assert "from_cache" not in stay
        assert "total_jpy" not in stay

    # area_include filters by English or Korean tokens
    res_inc = await mcp_server.search_rakuten_global(
        city="tokyo",
        checkin="2027-01-03",
        checkout="2027-01-08",
        area_include=["shinjuku", "이타바시"],
        use_live_fx=False,
        verbose=True,
    )
    assert res_inc["filtered_count"] == 2
    for stay in res_inc["stays"]:
        assert stay["bath"] == "confirmed_private"
        assert stay["from_cache"] is True
        assert "total_jpy" in stay


def test_compact_matrix_report_omits_paths_and_days_when_not_dry_run() -> None:
    out_leg = CompactOneWayLeg(
        direction="outbound",
        flight_date=date(2027, 1, 3),
        dep_airport="ICN",
        arr_airport="NRT",
        dep_time="08:00",
        arr_time="10:30",
        airline="Air Seoul",
        price_krw=200000,
        price_jpy=24000,
        duration_min=150,
    )
    ret_leg = CompactOneWayLeg(
        direction="return",
        flight_date=date(2027, 1, 8),
        dep_airport="NRT",
        arr_airport="ICN",
        dep_time="14:00",
        arr_time="16:40",
        airline="Air Premia",
        price_krw=210000,
        price_jpy=25200,
        duration_min=160,
    )
    snap = FlightMatrixSnapshot(
        matrix_id="ICN_to_NRT_2027-01-03_2027-01-08_min5",
        city="tokyo",
        origin="ICN",
        destination="NRT",
        range_start=date(2027, 1, 3),
        range_end=date(2027, 1, 8),
        min_nights=5,
        jpy_to_krw_rate=8.3,
        dry_run=False,
        json_path="/tmp/secret/local/matrix.json",
        outbound_days={
            "2027-01-03": FlightMatrixDaySnapshot(
                flight_date=date(2027, 1, 3),
                direction="outbound",
                origin="ICN",
                destination="NRT",
                status="ok",
                lowest_price_krw=200000,
                offers=[out_leg],
            )
        },
        return_days={
            "2027-01-08": FlightMatrixDaySnapshot(
                flight_date=date(2027, 1, 8),
                direction="return",
                origin="NRT",
                destination="ICN",
                status="ok",
                lowest_price_krw=210000,
                offers=[ret_leg],
            )
        },
    )
    pair = FlightMatrixPair(
        outbound_date=date(2027, 1, 3),
        return_date=date(2027, 1, 8),
        nights=5,
        total_price_krw=410000,
        total_price_jpy=49200,
        same_airline=False,
        outbound=out_leg,
        inbound=ret_leg,
    )

    compact_live = mcp_server._compact_matrix_report(snap, [pair], verbose=False)
    assert "json_path" not in compact_live
    assert "outbound_days" not in compact_live
    assert "return_days" not in compact_live
    assert len(compact_live["top_combinations"]) == 1

    compact_dry = mcp_server._compact_matrix_report(
        snap.model_copy(update={"dry_run": True}), [], verbose=False
    )
    assert "json_path" not in compact_dry
    assert "outbound_days" in compact_dry
    assert "return_days" in compact_dry

    verbose = mcp_server._compact_matrix_report(snap, [pair], verbose=True)
    assert verbose["snapshot"]["json_path"] == "/tmp/secret/local/matrix.json"


async def test_search_stays_optional_unknown_and_verify_dry_run_guard() -> None:
    res_default = await mcp_server.search_stays(mock=True)
    assert res_default["recommended_count"] > 0
    assert len(res_default["top_stays"]) <= 6
    assert "review_unknown_stays" not in res_default
    assert "dates" in res_default["top_stays"][0]
    assert "per_night_jpy" not in res_default["top_stays"][0]

    res_with_unk = await mcp_server.search_stays(mock=True, include_unknown=True)
    assert "review_unknown_stays" in res_with_unk
    assert len(res_with_unk["review_unknown_stays"]) <= 3

    res_verbose = await mcp_server.search_stays(mock=True, verbose=True)
    assert "review_unknown_stays" in res_verbose

    res_verify_dry = await mcp_server.verify_top_candidates_logged_in(
        city="tokyo",
        range_start="2027-01-03",
        range_end="2027-01-08",
        nights=5,
        top_n=3,
        dry_run=True,
        mock=True,
    )
    assert res_verify_dry["dry_run"] is True
    assert "verified_stays" not in res_verify_dry


def test_compare_trip_windows_reuses_saved_flight_matrix(tmp_path: Path) -> None:
    settings = AppSettings(
        STAYFINDER_CACHE_DB_PATH=tmp_path / "cache.sqlite",
        SERPAPI_API_KEY="dummy-key",
    )
    cache = SQLiteCache(settings.cache_db_path)
    matrix_svc = FlightMatrixService(
        settings, cache, matrix_dir=tmp_path / "flight_matrices"
    )
    snap = FlightMatrixSnapshot(
        matrix_id="ICN_to_NRT_2027-01-03_2027-01-09_min5",
        city="tokyo",
        origin="ICN",
        destination="NRT",
        range_start=date(2027, 1, 3),
        range_end=date(2027, 1, 9),
        min_nights=5,
        adults=1,
        nonstop_only=True,
        outbound_times="5,11",
        return_times="12,23",
        jpy_to_krw_rate=8.3,
        outbound_days={
            "2027-01-03": FlightMatrixDaySnapshot(
                flight_date=date(2027, 1, 3),
                direction="outbound",
                origin="ICN",
                destination="NRT",
                status="ok",
                lowest_price_krw=185000,
                offers=[
                    CompactOneWayLeg(
                        direction="outbound",
                        flight_date=date(2027, 1, 3),
                        dep_airport="ICN",
                        arr_airport="NRT",
                        dep_time="08:00",
                        arr_time="10:30",
                        airline="Air Seoul",
                        price_krw=185000,
                        price_jpy=22289,
                        duration_min=150,
                    )
                ],
            ),
        },
        return_days={
            "2027-01-08": FlightMatrixDaySnapshot(
                flight_date=date(2027, 1, 8),
                direction="return",
                origin="NRT",
                destination="ICN",
                status="ok",
                lowest_price_krw=215000,
                offers=[
                    CompactOneWayLeg(
                        direction="return",
                        flight_date=date(2027, 1, 8),
                        dep_airport="NRT",
                        arr_airport="ICN",
                        dep_time="14:00",
                        arr_time="16:40",
                        airline="Air Premia",
                        price_krw=215000,
                        price_jpy=25904,
                        duration_min=160,
                    )
                ],
            ),
        },
    )
    matrix_svc._save_matrix(snap)

    planner = TripPlannerService(settings, cache, matrix_service=matrix_svc)

    # Dry-run reports 0 flight calls needed and 1 cache hit from matrix
    dry = asyncio.run(
        planner.compare_trip_windows(
            city="tokyo",
            origin="ICN",
            arrival_id="NRT",
            range_start=date(2027, 1, 3),
            range_end=date(2027, 1, 8),
            nights=5,
            outbound_times="5,11",
            return_times="12,23",
            include_stays=False,
            use_live_fx=False,
            dry_run=True,
        )
    )
    assert dry.flight_serpapi_calls_needed == 0
    assert dry.flight_cache_hits == 1

    # Live execution (include_stays=False) uses matrix with 0 API calls made
    live = asyncio.run(
        planner.compare_trip_windows(
            city="tokyo",
            origin="ICN",
            arrival_id="NRT",
            range_start=date(2027, 1, 3),
            range_end=date(2027, 1, 8),
            nights=5,
            outbound_times="5,11",
            return_times="12,23",
            include_stays=False,
            use_live_fx=False,
            dry_run=False,
        )
    )
    assert live.serpapi_calls_made == 0
    assert live.windows[0].flight_price_krw == 400000
    assert live.windows[0].flight_airline == "Air Seoul / Air Premia"
    assert live.windows[0].flight_duration_min == 310
    assert any("매트릭스 캐시를 재사용" in n for n in live.notes)
