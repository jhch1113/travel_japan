"""Tests for zero-API Airport<->Hub transit, checked baggage normalization, and unified cost ranking."""

from __future__ import annotations

from datetime import date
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
from core.pricing.airport_transit import (
    estimate_airport_transit,
    extract_airports_from_summary,
    resolve_city_hub,
)
from core.pricing.baggage import estimate_baggage_addon
from core.providers.serpapi_flights import build_flight_deeplinks
from core.services.flight_matrix_service import FlightMatrixService
from core.services.trip_service import TripPlannerService


def _make_settings(tmp_path: Path) -> AppSettings:
    return AppSettings(
        stayfinder_mode="local_personal",
        serpapi_api_key="dummy-key-for-unit-test",
        cache_db_path=tmp_path / "cache.sqlite3",
        browser_profile_dir=tmp_path / "profiles",
        jpy_to_krw_rate=8.31,
    )


def test_airport_transit_nrt_vs_hnd_and_open_jaw_and_coords() -> None:
    # Coordinate-based Haversine hub resolution
    assert resolve_city_hub("tokyo", lat=35.7140, lng=139.7770) == "ueno"
    assert resolve_city_hub("tokyo", lat=35.6900, lng=139.7000) == "shinjuku"
    assert resolve_city_hub("tokyo", area_name="아사쿠사 쿠라마에") == "asakusa"

    # Express NRT <-> Shinjuku vs HND <-> Shinjuku
    nrt_shinjuku = estimate_airport_transit(
        "NRT", "tokyo", area_name="신주쿠", mode="express", jpy_to_krw_rate=8.31
    )
    hnd_shinjuku = estimate_airport_transit(
        "HND", "tokyo", area_name="신주쿠", mode="express", jpy_to_krw_rate=8.31
    )
    assert nrt_shinjuku is not None and hnd_shinjuku is not None
    assert nrt_shinjuku.roundtrip_krw > hnd_shinjuku.roundtrip_krw + 25_000
    assert nrt_shinjuku.oneway_minutes > hnd_shinjuku.oneway_minutes

    # Open-jaw mixed airport (arrive NRT, depart HND)
    mixed = estimate_airport_transit(
        "NRT", "tokyo", departure_airport="HND", area_name="ueno", mode="express", jpy_to_krw_rate=8.31
    )
    assert mixed is not None
    assert mixed.roundtrip_jpy == 2580 + 680  # Skyliner + Keikyu/JR
    assert "/" in mixed.route_label

    # Budget mode is cheaper than express for NRT <-> Ueno
    ueno_budget = estimate_airport_transit("NRT", "tokyo", hub="ueno", mode="budget", jpy_to_krw_rate=8.31)
    ueno_express = estimate_airport_transit("NRT", "tokyo", hub="ueno", mode="express", jpy_to_krw_rate=8.31)
    assert ueno_budget is not None and ueno_express is not None
    assert ueno_budget.roundtrip_krw < ueno_express.roundtrip_krw

    assert extract_airports_from_summary("ICN 08:00->NRT 10:30", "HND 16:00->GMP 18:30") == ("NRT", "HND")


def test_checked_baggage_normalization() -> None:
    jin = estimate_baggage_addon(["진에어"], require_checked_baggage=True)
    assert jin.included_checked_kg == 15
    assert jin.addon_roundtrip_krw == 0

    jeju = estimate_baggage_addon(["제주항공"], require_checked_baggage=True)
    assert jeju.included_checked_kg == 0
    assert jeju.addon_roundtrip_krw == 70_000

    # When baggage is NOT required, add-on is 0
    jeju_no_bag = estimate_baggage_addon(["제주항공"], require_checked_baggage=False)
    assert jeju_no_bag.addon_roundtrip_krw == 0

    # Cross-airline: Jin Air (0) + Eastar (35,000 half RT)
    cross = estimate_baggage_addon(["진에어", "이스타항공"], require_checked_baggage=True)
    assert cross.addon_roundtrip_krw == 35_000

    # Explicit note overrides carrier default
    override_inc = estimate_baggage_addon(["제주항공"], baggage_note="위탁수하물 15kg", require_checked_baggage=True)
    assert override_inc.addon_roundtrip_krw == 0
    override_exc = estimate_baggage_addon(["진에어"], baggage_note="위탁수하물 미포함", require_checked_baggage=True)
    assert override_exc.addon_roundtrip_krw == 70_000


def test_zipair_deeplink_only_for_nrt() -> None:
    tokyo_links = build_flight_deeplinks(
        origin="ICN,GMP",
        city="tokyo",
        outbound_date=date(2027, 1, 3),
        return_date=date(2027, 1, 9),
    )
    assert any(dl.platform == "zipair" for dl in tokyo_links)

    osaka_links = build_flight_deeplinks(
        origin="ICN,GMP",
        city="osaka",
        outbound_date=date(2027, 1, 3),
        return_date=date(2027, 1, 9),
    )
    assert not any(dl.platform == "zipair" for dl in osaka_links)


def test_query_unified_fares_effective_total_flips_winner(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    cache = SQLiteCache(settings.cache_db_path)
    svc = FlightMatrixService(settings, cache, matrix_dir=tmp_path / "matrices")

    # Build snapshot where NRT looks cheaper on base fare (260k) than HND (285k),
    # and one-way split cross triggers self_transfer + fx_fee, plus unverified pruning gap
    snap = FlightMatrixSnapshot(
        matrix_id="eff_test",
        city="tokyo",
        origin="ICN,GMP",
        destination="NRT,HND",
        range_start=date(2027, 1, 3),
        range_end=date(2027, 1, 9),
        min_nights=5,
        jpy_to_krw_rate=8.31,
        verified_roundtrip_windows=1,
        total_possible_windows=3,
        outbound_days={
            "2027-01-03": FlightMatrixDaySnapshot(
                flight_date=date(2027, 1, 3),
                direction="outbound",
                origin="ICN,GMP",
                destination="NRT,HND",
                status="ok",
                lowest_price_krw=130_000,
                offers=[
                    CompactOneWayLeg(
                        flight_date=date(2027, 1, 3),
                        airline="제주항공",
                        dep_airport="ICN",
                        arr_airport="NRT",
                        dep_time="08:00",
                        arr_time="10:30",
                        price_krw=130_000,
                        price_jpy=15_644,
                    )
                ],
            ),
            "2027-01-04": FlightMatrixDaySnapshot(
                flight_date=date(2027, 1, 4),
                direction="outbound",
                origin="ICN,GMP",
                destination="NRT,HND",
                status="ok",
                lowest_price_krw=145_000,
                offers=[
                    CompactOneWayLeg(
                        flight_date=date(2027, 1, 4),
                        airline="이스타항공",
                        dep_airport="ICN",
                        arr_airport="NRT",
                        dep_time="08:30",
                        arr_time="11:00",
                        price_krw=145_000,
                        price_jpy=17_449,
                    )
                ],
            ),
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
                        airline="진에어",
                        dep_airport="NRT",
                        arr_airport="ICN",
                        dep_time="16:00",
                        arr_time="18:40",
                        price_krw=130_000,
                        price_jpy=15_644,
                    )
                ],
            )
        },
        roundtrip_fares={
            "2027-01-03~2027-01-09": [
                UnifiedFlightFare(
                    outbound_date=date(2027, 1, 3),
                    return_date=date(2027, 1, 9),
                    nights=6,
                    ticketing_type="google_roundtrip",
                    source_site="google_flights",
                    payment_condition="unconditional",
                    total_price_krw=285_000,
                    total_price_jpy=34_296,
                    airlines=["대한항공"],
                    outbound_summary="GMP 08:40->HND 10:55 대한항공",
                    return_detail_level="server_filtered",
                )
            ]
        },
    )

    # With transit (Shinjuku) + checked baggage + FX fee, HND Korean Air beats NRT split LCC!
    res = svc.query_unified_fares(
        snap,
        target_area="신주쿠",
        transit_mode="express",
        require_checked_baggage=True,
        include_fx_fee=True,
        top_k=5,
    )
    winner = res["fares"][0]
    assert winner.ticketing_type == "google_roundtrip"
    assert winner.arrival_airport == "HND"
    assert winner.baggage_addon_krw == 0
    assert winner.inferred_return_hint is not None

    split_fare = next(f for f in res["fares"] if f.ticketing_type == "oneway_split_cross")
    assert split_fare.risk_tag == "self_transfer"
    assert split_fare.fx_fee_krw > 0
    assert split_fare.baggage_addon_krw == 35_000  # Jeju (35k half) + Jin Air (0)
    assert split_fare.effective_total_krw > winner.effective_total_krw

    assert res["coverage"]["unverified_windows"] == 1
    assert res["coverage"]["min_unverified_ow_krw"] == 275_000


@pytest.mark.asyncio
async def test_compare_trip_windows_includes_airport_transit(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    cache = SQLiteCache(settings.cache_db_path)
    planner = TripPlannerService(settings, cache)

    report = await planner.compare_trip_windows(
        city="tokyo",
        origin="ICN",
        range_start=date(2027, 1, 3),
        range_end=date(2027, 1, 9),
        nights=5,
        priority_hubs=["신주쿠"],
        include_stays=False,
        mock=True,
        dry_run=False,
    )
    assert len(report.windows) >= 1
    w0 = report.windows[0]
    assert w0.airport_transit_rt_krw is not None and w0.airport_transit_rt_krw > 0
    assert w0.airport_transit_min is not None and w0.airport_transit_min > 0
    assert w0.true_trip_total_krw == (w0.combined_total_krw or 0) + w0.airport_transit_rt_krw
