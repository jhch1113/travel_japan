"""Comprehensive regression tests for P0-P3 fixes and flight cache freshness."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from core.cache.sqlite_cache import SQLiteCache
from core.config import AppSettings
from core.models.flight import (
    CompactOneWayLeg,
    FlightMatrixDaySnapshot,
    FlightMatrixSnapshot,
    UnifiedFlightFare,
)
from core.models.query import DateStay
from core.pricing.airport_transit import format_stay_airport_access
from core.providers.naver_flights_browser import NaverFlightsBrowserProvider
from core.services.flight_matrix_service import FlightMatrixService
from core.services.trip_service import TripPlannerService
from interfaces import mcp_server


def _make_settings(tmp_path: Path, *, flight_ttl: int = 3600) -> AppSettings:
    return AppSettings(
        stayfinder_mode="local_personal",
        serpapi_api_key="dummy-key-for-unit-test",
        cache_db_path=tmp_path / "cache.sqlite3",
        browser_profile_dir=tmp_path / "profiles",
        jpy_to_krw_rate=8.31,
        flight_cache_ttl_seconds=flight_ttl,
    )


def test_early_pruning_inversion_fix_hnd_survives_dedup(tmp_path: Path) -> None:
    """Same date has NRT Jeju Air (₩255k) AND HND Jin Air (₩285k) as oneway_split_same.

    Old code pruned HND Jin Air BEFORE adding transit+baggage.
    New code MUST enrich all pairs first so HND Jin Air survives dedup and wins #1.
    """
    settings = _make_settings(tmp_path)
    cache = SQLiteCache(settings.cache_db_path)
    svc = FlightMatrixService(settings, cache, matrix_dir=tmp_path / "matrices")

    snap = FlightMatrixSnapshot(
        matrix_id="pruning_fix_test",
        city="tokyo",
        origin="ICN,GMP",
        destination="NRT,HND",
        range_start=date(2027, 1, 3),
        range_end=date(2027, 1, 9),
        min_nights=5,
        jpy_to_krw_rate=8.31,
        outbound_days={
            "2027-01-03": FlightMatrixDaySnapshot(
                flight_date=date(2027, 1, 3),
                direction="outbound",
                origin="ICN,GMP",
                destination="NRT,HND",
                status="ok",
                lowest_price_krw=125_000,
                offers=[
                    CompactOneWayLeg(
                        flight_date=date(2027, 1, 3),
                        airline="제주항공",
                        dep_airport="ICN",
                        arr_airport="NRT",
                        dep_time="08:00",
                        arr_time="10:30",
                        price_krw=125_000,
                        price_jpy=15_042,
                    ),
                    CompactOneWayLeg(
                        flight_date=date(2027, 1, 3),
                        airline="진에어",
                        dep_airport="GMP",
                        arr_airport="HND",
                        dep_time="08:40",
                        arr_time="10:55",
                        price_krw=140_000,
                        price_jpy=16_847,
                    ),
                ],
            )
        },
        return_days={
            "2027-01-09": FlightMatrixDaySnapshot(
                flight_date=date(2027, 1, 9),
                direction="return",
                origin="NRT,HND",
                destination="ICN,GMP",
                status="ok",
                lowest_price_krw=130_000,
                offers=[
                    CompactOneWayLeg(
                        flight_date=date(2027, 1, 9),
                        airline="제주항공",
                        dep_airport="NRT",
                        arr_airport="ICN",
                        dep_time="15:00",
                        arr_time="17:40",
                        price_krw=130_000,
                        price_jpy=15_644,
                    ),
                    CompactOneWayLeg(
                        flight_date=date(2027, 1, 9),
                        airline="진에어",
                        dep_airport="HND",
                        arr_airport="GMP",
                        dep_time="16:00",
                        arr_time="18:30",
                        price_krw=145_000,
                        price_jpy=17_449,
                    ),
                ],
            )
        },
    )

    res = svc.query_unified_fares(
        snap,
        target_area="신주쿠",
        transit_mode="express",
        require_checked_baggage=True,
        max_total_krw=320_000,
        top_k=5,
    )
    assert len(res["fares"]) >= 1
    winner = res["fares"][0]
    assert winner.arrival_airport == "HND"
    assert winner.airlines == ["진에어"]
    assert winner.baggage_addon_krw == 0
    assert winner.effective_total_krw <= 320_000
    assert "freshness" in res
    assert res["freshness"]["ttl_minutes"] == 60
    assert res["freshness"]["is_stale"] is False


@pytest.mark.asyncio
async def test_build_matrix_preserves_prior_roundtrip_fares(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    cache = SQLiteCache(settings.cache_db_path)
    svc = FlightMatrixService(settings, cache, matrix_dir=tmp_path / "matrices")

    # Initial build with roundtrip + naver
    snap1 = await svc.build_matrix(
        city="tokyo",
        origin="ICN,GMP",
        range_start=date(2027, 1, 3),
        range_end=date(2027, 1, 9),
        min_nights=5,
        dry_run=False,
        mock=True,
        verify_roundtrip_top_k=1,
        include_naver=True,
    )
    assert len(snap1.roundtrip_fares) == 1
    saved_key = next(iter(snap1.roundtrip_fares.keys()))
    assert len(snap1.roundtrip_fares[saved_key]) > 0

    # Subsequent one-way-only refresh with force_refresh=False MUST preserve roundtrip_fares
    snap2 = await svc.build_matrix(
        city="tokyo",
        origin="ICN,GMP",
        range_start=date(2027, 1, 3),
        range_end=date(2027, 1, 9),
        min_nights=5,
        dry_run=False,
        mock=True,
        verify_roundtrip_top_k=0,
        include_naver=False,
        force_refresh=False,
    )
    assert saved_key in snap2.roundtrip_fares
    assert snap2.verified_roundtrip_windows == 1


def test_trip_service_rejects_stale_matrix_and_uses_naver_rt(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path, flight_ttl=3600)
    cache = SQLiteCache(settings.cache_db_path)
    matrix_svc = FlightMatrixService(settings, cache, matrix_dir=tmp_path / "matrices")
    planner = TripPlannerService(settings, cache, matrix_service=matrix_svc)

    # 1. Stale matrix (3h old > 1h TTL) must NOT be reused
    stale_snap = FlightMatrixSnapshot(
        matrix_id="ICN_to_NRT_stale",
        city="tokyo",
        origin="ICN",
        destination="NRT",
        range_start=date(2027, 1, 3),
        range_end=date(2027, 1, 8),
        min_nights=5,
        jpy_to_krw_rate=8.31,
        updated_at=datetime.now(timezone.utc) - timedelta(hours=3),
        outbound_days={
            "2027-01-03": FlightMatrixDaySnapshot(
                flight_date=date(2027, 1, 3),
                direction="outbound",
                origin="ICN",
                destination="NRT",
                status="ok",
                lowest_price_krw=150_000,
                offers=[
                    CompactOneWayLeg(
                        flight_date=date(2027, 1, 3),
                        airline="제주항공",
                        dep_airport="ICN",
                        arr_airport="NRT",
                        dep_time="08:00",
                        arr_time="10:30",
                        price_krw=150_000,
                        price_jpy=18_051,
                    )
                ],
            )
        },
        return_days={
            "2027-01-08": FlightMatrixDaySnapshot(
                flight_date=date(2027, 1, 8),
                direction="return",
                origin="NRT",
                destination="ICN",
                status="ok",
                lowest_price_krw=150_000,
                offers=[
                    CompactOneWayLeg(
                        flight_date=date(2027, 1, 8),
                        airline="제주항공",
                        dep_airport="NRT",
                        arr_airport="ICN",
                        dep_time="15:00",
                        arr_time="17:40",
                        price_krw=150_000,
                        price_jpy=18_051,
                    )
                ],
            )
        },
    )
    matrix_svc._save_matrix(stale_snap)

    stays = [DateStay(checkin=date(2027, 1, 3), checkout=date(2027, 1, 8), nights=5)]
    stale_hits = planner._lookup_matrix_window_flights(
        origin="ICN",
        destination="NRT",
        adults=1,
        nonstop_only=True,
        outbound_times=None,
        return_times=None,
        max_flight_price_krw=None,
        stays=stays,
    )
    assert stale_hits == {}

    # 2. Fresh matrix with cheaper Naver RT unconditional fare MUST be preferred
    fresh_snap = stale_snap.model_copy(
        update={
            "matrix_id": "ICN_to_NRT_fresh",
            "updated_at": datetime.now(timezone.utc),
            "roundtrip_fares": {
                "2027-01-03~2027-01-08": [
                    UnifiedFlightFare(
                        outbound_date=date(2027, 1, 3),
                        return_date=date(2027, 1, 8),
                        nights=5,
                        ticketing_type="naver_roundtrip",
                        source_site="naver_flights",
                        payment_condition="unconditional",
                        total_price_krw=260_000,
                        total_price_jpy=31_288,
                        airlines=["진에어"],
                        outbound_summary="ICN 08:15->NRT 10:45 진에어",
                        return_summary="NRT 16:00->ICN 18:40 진에어",
                    )
                ]
            },
        }
    )
    matrix_svc._save_matrix(fresh_snap)
    fresh_hits = planner._lookup_matrix_window_flights(
        origin="ICN",
        destination="NRT",
        adults=1,
        nonstop_only=True,
        outbound_times=None,
        return_times=None,
        max_flight_price_krw=None,
        stays=stays,
    )
    assert "2027-01-03" in fresh_hits
    assert fresh_hits["2027-01-03"]["price_krw"] == 260_000
    assert fresh_hits["2027-01-03"]["source_site"] == "naver_flights"


@pytest.mark.asyncio
async def test_naver_nonstop_guard_and_batch_windows(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    cache = SQLiteCache(settings.cache_db_path)
    prov = NaverFlightsBrowserProvider(settings, cache)

    # Defensive nonstop_only filter
    raw = [
        {
            "price_krw": 200_000,
            "stops": 1,
            "payment_condition": "unconditional",
            "airlines": ["제주항공"],
            "out_dep_time": "08:00",
            "ret_dep_time": "15:00",
        },
        {
            "price_krw": 260_000,
            "stops": 0,
            "payment_condition": "unconditional",
            "airlines": ["진에어"],
            "out_dep_time": "08:30",
            "ret_dep_time": "15:30",
        },
    ]
    filtered = prov._filter_and_convert(
        raw,
        outbound_date=date(2027, 1, 3),
        return_date=date(2027, 1, 8),
        nonstop_only=True,
    )
    assert len(filtered) == 1
    assert filtered[0].stops == 0
    assert filtered[0].total_price_krw == 260_000

    # Batch windows via single call
    batch = await prov.search_roundtrip_windows(
        windows=[
            (date(2027, 1, 3), date(2027, 1, 8)),
            (date(2027, 1, 4), date(2027, 1, 9)),
        ],
        mock=True,
    )
    assert set(batch.keys()) == {"2027-01-03~2027-01-08", "2027-01-04~2027-01-09"}
    assert all(len(v["fares"]) > 0 for v in batch.values())


@pytest.mark.asyncio
async def test_mcp_token_dedup_and_airport_access_helper() -> None:
    tokyo_access = format_stay_airport_access("tokyo", area_name="우에노")
    assert tokyo_access is not None
    assert "NRT" in tokyo_access and "HND" in tokyo_access

    osaka_access = format_stay_airport_access("osaka", area_name="난바")
    assert osaka_access is not None and "KIX" in osaka_access

    # MCP batch Naver uses ultra-compact _mini_unified_fare for best_*
    res = await mcp_server.search_naver_flights(
        windows=["2027-01-03~2027-01-08", "2027-01-04~2027-01-09"],
        mock=True,
    )
    assert res["window_count"] == 2
    w0 = res["windows"][0]
    assert "best_unconditional" in w0
    assert "out" not in w0["best_unconditional"]  # mini summary avoids full duplication
    assert "ret" not in w0["best_unconditional"]
