"""Tests for hybrid ticketing-type comparison, deep_search isolation, and Naver Flights adapter."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from core.cache.sqlite_cache import SQLiteCache
from core.config import AppSettings
from core.models.flight import CompactOneWayLeg, FlightMatrixPair, FlightMatrixSnapshot
from core.models.query import ExecutionMode
from core.providers.naver_flights_browser import (
    NaverFlightsBrowserProvider,
    classify_naver_payment_condition,
    extract_naver_flights_from_api_payload,
    extract_naver_flights_from_dom_cards,
    parse_time_window_hours,
    time_in_window,
)
from core.providers.serpapi_flights import SerpApiFlightsProvider
from core.services.flight_matrix_service import (
    FlightMatrixService,
    build_matrix_id,
    select_hybrid_candidate_windows,
)


def _make_settings(tmp_path: Path, *, mode: ExecutionMode = ExecutionMode.LOCAL_PERSONAL) -> AppSettings:
    return AppSettings(
        stayfinder_mode=mode.value,
        serpapi_api_key="dummy-key-for-unit-test",
        cache_db_path=tmp_path / "cache.sqlite3",
        browser_profile_dir=tmp_path / "profiles",
        jpy_to_krw_rate=8.31,
    )


def _make_pair(out_d: date, ret_d: date, price_krw: int, airline: str = "Jeju Air") -> FlightMatrixPair:
    half = price_krw // 2
    o = CompactOneWayLeg(
        flight_date=out_d,
        airline=airline,
        dep_airport="ICN",
        arr_airport="NRT",
        dep_time="08:00",
        arr_time="10:30",
        stops=0,
        price_krw=half,
        price_jpy=int(round(half / 8.31)),
    )
    r = CompactOneWayLeg(
        flight_date=ret_d,
        airline=airline,
        dep_airport="NRT",
        arr_airport="ICN",
        dep_time="15:00",
        arr_time="17:40",
        stops=0,
        price_krw=price_krw - half,
        price_jpy=int(round((price_krw - half) / 8.31)),
    )
    return FlightMatrixPair(
        outbound_date=out_d,
        return_date=ret_d,
        nights=(ret_d - out_d).days,
        total_price_krw=price_krw,
        total_price_jpy=o.price_jpy + r.price_jpy,
        same_airline=True,
        outbound=o,
        inbound=r,
    )


def test_select_hybrid_candidate_windows_duration_stratified() -> None:
    pairs = [
        _make_pair(date(2027, 1, 3), date(2027, 1, 8), 250_000),  # 5N
        _make_pair(date(2027, 1, 4), date(2027, 1, 9), 255_000),  # 5N
        _make_pair(date(2027, 1, 5), date(2027, 1, 10), 258_000),  # 5N
        _make_pair(date(2027, 1, 3), date(2027, 1, 9), 270_000),  # 6N
        _make_pair(date(2027, 1, 3), date(2027, 1, 10), 285_000),  # 7N
    ]
    chosen = select_hybrid_candidate_windows(pairs, top_k=3, verify_all=False)
    nights_picked = {n for _, _, n in chosen}
    assert nights_picked == {5, 6, 7}, f"Expected all night counts represented, got {chosen}"

    all_windows = select_hybrid_candidate_windows(pairs, top_k=2, verify_all=True)
    assert len(all_windows) == 5


def test_deep_search_param_and_cache_key_isolation(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    cache = SQLiteCache(settings.cache_db_path)
    prov = SerpApiFlightsProvider(settings, cache)

    p_shallow = prov.build_query_params(
        origin="ICN,GMP",
        arrival_id="NRT,HND",
        outbound_date=date(2027, 1, 3),
        return_date=date(2027, 1, 9),
        deep_search=False,
    )
    p_deep = prov.build_query_params(
        origin="ICN,GMP",
        arrival_id="NRT,HND",
        outbound_date=date(2027, 1, 3),
        return_date=date(2027, 1, 9),
        deep_search=True,
    )
    assert "deep_search" not in p_shallow
    assert p_deep["deep_search"] == "true"

    k_rt_s = prov.cache_key_for(
        origin="ICN,GMP",
        arrival_id="NRT,HND",
        outbound_date=date(2027, 1, 3),
        return_date=date(2027, 1, 9),
        deep_search=False,
    )
    k_rt_d = prov.cache_key_for(
        origin="ICN,GMP",
        arrival_id="NRT,HND",
        outbound_date=date(2027, 1, 3),
        return_date=date(2027, 1, 9),
        deep_search=True,
    )
    assert k_rt_s != k_rt_d

    k_ow_s = prov.oneway_cache_key_for(
        origin="ICN,GMP",
        arrival_id="NRT,HND",
        flight_date=date(2027, 1, 3),
        deep_search=False,
    )
    k_ow_d = prov.oneway_cache_key_for(
        origin="ICN,GMP",
        arrival_id="NRT,HND",
        flight_date=date(2027, 1, 3),
        deep_search=True,
    )
    assert k_ow_s != k_ow_d

    id_s = build_matrix_id(
        origin="ICN,GMP",
        destination="NRT,HND",
        range_start=date(2027, 1, 3),
        range_end=date(2027, 1, 11),
        min_nights=5,
        deep_search=False,
    )
    id_d = build_matrix_id(
        origin="ICN,GMP",
        destination="NRT,HND",
        range_start=date(2027, 1, 3),
        range_end=date(2027, 1, 11),
        min_nights=5,
        deep_search=True,
    )
    assert id_s != id_d
    assert id_d.endswith("_deep")


def test_naver_parsers_and_payment_classification() -> None:
    assert parse_time_window_hours("5,11") == (5, 11)
    assert time_in_window("08:15", "5,11") is True
    assert time_in_window("15:40", "5,11") is False
    assert time_in_window("15:40", None) is True

    assert classify_naver_payment_condition("삼성카드 결제 시 할인") == ("card_discount", "삼성카드")
    assert classify_naver_payment_condition("네이버페이 추가할인") == ("card_discount", "네이버페이")
    assert classify_naver_payment_condition("성인/일반 직항") == ("unconditional", None)

    api_recs = extract_naver_flights_from_api_payload(
        {
            "fares": [
                {
                    "price": 245000,
                    "airlines": ["진에어"],
                    "outbound": {"depAirport": "ICN", "depTime": "08:10", "arrAirport": "NRT", "arrTime": "10:40"},
                    "return": {"depAirport": "NRT", "depTime": "16:00", "arrAirport": "ICN", "arrTime": "18:45"},
                    "cardName": "현대카드",
                    "baggageNote": "위탁수하물 15kg",
                }
            ]
        },
        outbound_date=date(2027, 1, 3),
        return_date=date(2027, 1, 9),
        booking_url="https://flight.naver.com/test",
    )
    assert len(api_recs) == 1
    assert api_recs[0]["payment_condition"] == "card_discount"
    assert api_recs[0]["payment_note"] == "현대카드"
    assert api_recs[0]["price_krw"] == 245000

    dom_recs = extract_naver_flights_from_dom_cards(
        [
            "제주항공 09:00 ICN 11:30 NRT 직항 15:20 NRT 18:00 ICN 직항 위탁수하물 미포함 성인/일반 왕복 262,000원",
            "진에어 08:20 ICN 10:50 NRT 직항 16:30 NRT 19:10 ICN 직항 삼성카드 할인 왕복 241,000원",
        ],
        outbound_date=date(2027, 1, 3),
        return_date=date(2027, 1, 9),
        booking_url="https://flight.naver.com/test",
    )
    assert len(dom_recs) == 2
    assert dom_recs[0]["payment_condition"] == "unconditional"
    assert dom_recs[0]["baggage_note"] == "위탁수하물 미포함"
    assert dom_recs[1]["payment_condition"] == "card_discount"
    assert dom_recs[1]["price_krw"] == 241000


@pytest.mark.asyncio
async def test_naver_provider_public_api_blocked_and_mock_cache(tmp_path: Path) -> None:
    pub_settings = _make_settings(tmp_path, mode=ExecutionMode.PUBLIC_API)
    cache = SQLiteCache(pub_settings.cache_db_path)
    pub_prov = NaverFlightsBrowserProvider(pub_settings, cache)
    with pytest.raises(PermissionError):
        await pub_prov.search_roundtrip_window(
            outbound_date=date(2027, 1, 3),
            return_date=date(2027, 1, 9),
            mock=False,
        )

    local_settings = _make_settings(tmp_path, mode=ExecutionMode.LOCAL_PERSONAL)
    local_prov = NaverFlightsBrowserProvider(local_settings, cache)
    fares_1, cached_1, _ = await local_prov.search_roundtrip_window(
        outbound_date=date(2027, 1, 3),
        return_date=date(2027, 1, 9),
        outbound_times="5,11",
        return_times="12,23",
        include_card_discounts=True,
        mock=True,
    )
    assert cached_1 is False
    assert len(fares_1) == 2  # afternoon outbound excluded
    assert fares_1[0].payment_condition == "card_discount"
    assert fares_1[1].payment_condition == "unconditional"

    # Re-filtering with include_card_discounts=False MUST hit cache (0 browser opens)
    fares_2, cached_2, _ = await local_prov.search_roundtrip_window(
        outbound_date=date(2027, 1, 3),
        return_date=date(2027, 1, 9),
        outbound_times="5,11",
        return_times="12,23",
        include_card_discounts=False,
        mock=True,
    )
    assert cached_2 is True
    assert len(fares_2) == 1
    assert fares_2[0].payment_condition == "unconditional"


@pytest.mark.asyncio
async def test_hybrid_flight_matrix_unifies_ticketing_types(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    cache = SQLiteCache(settings.cache_db_path)
    svc = FlightMatrixService(settings, cache, matrix_dir=tmp_path / "matrices")

    # Dry-run quota accounting includes round-trip upper bound
    dry_snap = await svc.build_matrix(
        city="tokyo",
        origin="ICN,GMP",
        range_start=date(2027, 1, 3),
        range_end=date(2027, 1, 11),
        min_nights=5,
        dry_run=True,
        verify_roundtrip_top_k=3,
        include_naver=True,
    )
    assert dry_snap.serpapi_calls_planned == 8 + 3  # 4 out + 4 ret + 3 RT upper bound
    assert any("네이버" in n for n in dry_snap.notes)

    # Full mock hybrid run
    snap = await svc.build_matrix(
        city="tokyo",
        origin="ICN,GMP",
        range_start=date(2027, 1, 3),
        range_end=date(2027, 1, 10),
        min_nights=5,
        outbound_times="5,11",
        return_times="12,23",
        dry_run=False,
        mock=True,
        deep_search=True,
        verify_roundtrip_top_k=2,
        include_naver=True,
    )
    assert snap.deep_search is True
    assert snap.verified_roundtrip_windows == 2
    assert snap.total_possible_windows == 6
    assert len(snap.roundtrip_fares) == 2

    unified_all = svc.query_unified_fares(snap, include_card_discounts=True, top_k=10)
    assert unified_all["best_conditional"] is not None
    assert unified_all["best_conditional"].source_site == "naver_flights"
    assert unified_all["best_unconditional"] is not None
    assert unified_all["best_unconditional"].payment_condition == "unconditional"
    assert "google_roundtrip" in unified_all["by_ticketing_type"]
    assert "naver_roundtrip" in unified_all["by_ticketing_type"]
    assert unified_all["by_ticketing_type"]["google_roundtrip"].return_detail_level == "server_filtered"
    assert unified_all["by_ticketing_type"]["naver_roundtrip"].return_detail_level == "exact"

    unified_uncond = svc.query_unified_fares(snap, include_card_discounts=False, top_k=10)
    assert all(f.payment_condition == "unconditional" for f in unified_uncond["fares"])
    assert unified_uncond["best_conditional"] is None


def test_legacy_matrix_json_backward_compatibility(tmp_path: Path) -> None:
    legacy_dir = tmp_path / "matrices"
    legacy_dir.mkdir()
    legacy_payload = {
        "matrix_id": "legacy_test",
        "city": "tokyo",
        "origin": "ICN,GMP",
        "destination": "NRT,HND",
        "range_start": "2027-01-03",
        "range_end": "2027-01-09",
        "min_nights": 5,
        "jpy_to_krw_rate": 8.31,
        "outbound_days": {},
        "return_days": {},
    }
    (legacy_dir / "legacy_test.json").write_text(
        json.dumps(legacy_payload), encoding="utf-8"
    )
    settings = _make_settings(tmp_path)
    cache = SQLiteCache(settings.cache_db_path)
    svc = FlightMatrixService(settings, cache, matrix_dir=legacy_dir)
    snap = svc.load_matrix("legacy_test")
    assert isinstance(snap, FlightMatrixSnapshot)
    assert snap.deep_search is False
    assert snap.roundtrip_fares == {}
    assert snap.verified_roundtrip_windows == 0
