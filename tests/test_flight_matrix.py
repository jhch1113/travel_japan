"""Tests for one-way split flight matrix caching, JSON persistence, price diffs & 0-call queries."""

from __future__ import annotations

import asyncio
import json
from datetime import date
from pathlib import Path

from core.cache.sqlite_cache import SQLiteCache
from core.config import AppSettings
from core.providers.serpapi_flights import (
    SerpApiFlightsProvider,
    _build_mock_oneway_flights_payload,
    parse_oneway_flights_payload,
)
from core.services.flight_matrix_service import (
    FlightMatrixService,
    compute_matrix_dates,
)
from interfaces.mcp_server import _compact_matrix_report


def _make_settings(tmp_path: Path, *, with_key: bool = True) -> AppSettings:
    return AppSettings(
        STAYFINDER_CACHE_DB_PATH=tmp_path / "cache.sqlite",
        SERPAPI_API_KEY="test-dummy-key" if with_key else None,
    )


def test_compute_matrix_dates_jan3_to_jan11_min5() -> None:
    out_d, ret_d, pairs = compute_matrix_dates(
        date(2027, 1, 3), date(2027, 1, 11), min_nights=5
    )
    assert [d.isoformat() for d in out_d] == [
        "2027-01-03",
        "2027-01-04",
        "2027-01-05",
        "2027-01-06",
    ]
    assert [d.isoformat() for d in ret_d] == [
        "2027-01-08",
        "2027-01-09",
        "2027-01-10",
        "2027-01-11",
    ]
    # 5N(4) + 6N(3) + 7N(2) + 8N(1) = 10 round-trip combos from only 4+4=8 one-way queries
    assert pairs == 10


def test_oneway_query_params_and_time_window_filtering(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    cache = SQLiteCache(settings.cache_db_path)
    prov = SerpApiFlightsProvider(settings, cache)

    params = prov.build_oneway_query_params(
        origin="ICN,GMP",
        arrival_id="NRT,HND",
        flight_date=date(2027, 1, 3),
        nonstop_only=True,
        outbound_times="5,11",
    )
    assert params["engine"] == "google_flights"
    assert params["type"] == 2
    assert params["stops"] == 1
    assert params["outbound_times"] == "5,11"
    assert "return_date" not in params

    # Mock outbound includes 15:30 T'way which must be filtered out by 5,11
    raw_out = _build_mock_oneway_flights_payload(
        origin="ICN,GMP",
        destination="NRT,HND",
        flight_date=date(2027, 1, 3),
        direction="outbound",
        outbound_times="5,11",
    )
    snap_out = parse_oneway_flights_payload(
        raw_out,
        direction="outbound",
        origin="ICN,GMP",
        destination="NRT,HND",
        flight_date=date(2027, 1, 3),
        time_window="5,11",
    )
    assert len(snap_out.offers) == 3
    assert all(int(o.dep_time.split(":")[0]) <= 11 for o in snap_out.offers)

    # Mock return includes 08:50 Air Seoul which must be filtered out by 12,23
    raw_ret = _build_mock_oneway_flights_payload(
        origin="NRT,HND",
        destination="ICN,GMP",
        flight_date=date(2027, 1, 8),
        direction="return",
        outbound_times="12,23",
    )
    snap_ret = parse_oneway_flights_payload(
        raw_ret,
        direction="return",
        origin="NRT,HND",
        destination="ICN,GMP",
        flight_date=date(2027, 1, 8),
        time_window="12,23",
    )
    assert len(snap_ret.offers) == 3
    assert all(int(o.dep_time.split(":")[0]) >= 12 for o in snap_ret.offers)


def test_build_matrix_dry_run_and_mock_json_persistence_and_diff(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    cache = SQLiteCache(settings.cache_db_path)
    svc = FlightMatrixService(settings, cache, matrix_dir=tmp_path / "matrices")

    # 1. dry_run checks planned calls = 8 (4 out + 4 ret) without saving JSON
    dry = asyncio.run(
        svc.build_matrix(
            city="tokyo",
            origin="ICN,GMP",
            range_start=date(2027, 1, 3),
            range_end=date(2027, 1, 11),
            min_nights=5,
            outbound_times="5,11",
            return_times="12,23",
            dry_run=True,
            use_live_fx=False,
        )
    )
    assert dry.dry_run is True
    assert dry.serpapi_calls_planned == 8
    assert dry.serpapi_calls_made == 0
    assert dry.json_path is None
    assert len(dry.outbound_days) == 4
    assert len(dry.return_days) == 4

    # 2. mock build writes compact JSON & allows 0-call local queries
    snap = asyncio.run(
        svc.build_matrix(
            city="tokyo",
            origin="ICN,GMP",
            range_start=date(2027, 1, 3),
            range_end=date(2027, 1, 11),
            min_nights=5,
            outbound_times="5,11",
            return_times="12,23",
            dry_run=False,
            mock=True,
            use_live_fx=False,
        )
    )
    assert snap.json_path is not None
    saved_file = Path(snap.json_path)
    assert saved_file.exists()

    loaded = svc.load_matrix(snap.matrix_id)
    assert loaded.matrix_id == snap.matrix_id
    all_pairs = svc.query_combinations(loaded, top_k=20)
    assert len(all_pairs) == 10

    # Local filters work without API calls
    only_6n = svc.query_combinations(loaded, min_nights=6, max_nights=6, top_k=10)
    assert len(only_6n) == 3
    assert all(p.nights == 6 for p in only_6n)

    same_air = svc.query_combinations(loaded, same_airline_only=True, top_k=10)
    assert all(p.same_airline for p in same_air)

    no_jan10 = svc.query_combinations(
        loaded, exclude_return_dates=["2027-01-10"], top_k=20
    )
    assert all(p.return_date.isoformat() != "2027-01-10" for p in no_jan10)

    # 3. Mutate saved JSON prior lowest price and rebuild -> detects price_changes diff
    raw_json = json.loads(saved_file.read_text(encoding="utf-8"))
    orig_low = raw_json["outbound_days"]["2027-01-03"]["lowest_price_krw"]
    raw_json["outbound_days"]["2027-01-03"]["lowest_price_krw"] = orig_low + 15000
    saved_file.write_text(json.dumps(raw_json, ensure_ascii=False), encoding="utf-8")

    refreshed = asyncio.run(
        svc.build_matrix(
            city="tokyo",
            origin="ICN,GMP",
            range_start=date(2027, 1, 3),
            range_end=date(2027, 1, 11),
            min_nights=5,
            outbound_times="5,11",
            return_times="12,23",
            dry_run=False,
            mock=True,
            use_live_fx=False,
        )
    )
    assert len(refreshed.price_changes) == 1
    assert refreshed.price_changes[0]["date"] == "2027-01-03"
    assert refreshed.price_changes[0]["delta_krw"] == -15000

    # 4. Compact MCP report stays lightweight compared to verbose
    compact = _compact_matrix_report(refreshed, all_pairs[:6], verbose=False)
    verbose = _compact_matrix_report(refreshed, all_pairs[:6], verbose=True)
    compact_chars = len(json.dumps(compact, ensure_ascii=False))
    verbose_chars = len(json.dumps(verbose, ensure_ascii=False))
    assert compact_chars < 3600
    assert compact_chars < verbose_chars * 0.5
