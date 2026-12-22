"""Regression tests covering code audit fixes (logic bugs, security, leaks, token slimming)."""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from core.browser.profile_manager import BrowserProfileManager
from core.cache.airbnb_cache import AirbnbMetadataStore
from core.cache.sqlite_cache import SQLiteCache
from core.classifiers.room_bath import classify_room_and_bathroom
from core.config import AppSettings
from core.models.airbnb_detail import AirbnbDetailInspection
from core.models.offer import BathroomStatus, LoginContext, PlatformOffer
from core.models.query import DateStay, DateWindowSpec, ExecutionMode, LocationFilter, PlatformId, RoomFilter, SearchQuery
from core.models.result import NearbySummary
from core.pipeline.dedup import merge_offers_into_stays, normalize_stay_name
from core.pricing.currency import build_price_breakdown
from core.providers.airbnb_browser import (
    AirbnbBrowserProvider,
    extract_airbnb_detail_from_html,
    extract_airbnb_listings_from_html,
)
from core.providers.ota_verifier import extract_ota_logged_in_total_jpy
from core.providers.serpapi_hotels import SerpApiHotelsProvider
from core.services.flight_matrix_service import FlightMatrixService
from core.services.search_service import StaySearchService
from interfaces import mcp_server


def test_airbnb_detail_mixed_bath_nested_review_and_entire_home() -> None:
    html = (
        "<html><body>"
        "<h1>신주쿠구 아파트 전체</h1>"
        "<div>최대 인원 2명 · 침실 1개 · 욕실 1개</div>"
        "<div>객실 내 전용 욕실이 있고 일부 층에는 공용 욕실 안내도 있습니다.</div>"
        "<div>호스텔 근처가 아니라 조용한 주택가입니다.</div>"
        '<div data-review-id="r1"><div><span>민수</span></div>'
        '<div><p>역에서 정말 가깝고 방이 아주 깨끗하고 조용해서 5박 동안 만족했습니다!</p></div></div>'
        "<div>총액 ₩250,000</div>"
        "<div>비슷한 숙소</div><div>총액 ₩999,999</div>"
        "</body></html>"
    )
    detail = extract_airbnb_detail_from_html(
        html,
        room_id="12345",
        url="https://www.airbnb.co.kr/rooms/12345",
        checkin=date(2027, 1, 3),
        checkout=date(2027, 1, 8),
        jpy_to_krw_rate=8.3,
    )
    # Mixed private+shared branch is now reachable -> UNKNOWN
    assert detail.bathroom_status == BathroomStatus.UNKNOWN
    assert "혼재" in detail.bathroom_summary
    # Nested div review text is not truncated early
    assert any("정말 가깝고 방이 아주 깨끗" in rv for rv in detail.review_highlights)
    # Price comes from main_text, not "비슷한 숙소" footer
    assert detail.total_price_krw is not None and abs(detail.total_price_krw - 250000) <= 10


def test_airbnb_cross_month_february_span() -> None:
    # 2027 is non-leap: Feb has 28 days -> 2월 26일~3월 2일 is 4 nights (not 7!)
    html = (
        '<div data-testid="card-container">'
        '<a href="/rooms/555666"></a>'
        '<div data-testid="listing-card-title">신주쿠구 스튜디오</div>'
        "<div>2월 26일~3월 2일</div>"
        "<div>4.82 (40)</div>"
        "<div>총액 ₩200,000</div>"
        "</div>"
    )
    items = extract_airbnb_listings_from_html(
        html, jpy_to_krw_rate=8.0, nights=4, reference_year=2027
    )
    assert len(items) == 1
    assert items[0]["room_id"] == "555666"


def test_room_bath_fallback_and_dedup_do_not_falsely_confirm_private() -> None:
    cls = classify_room_and_bathroom(
        hotel_name="Hotel Meigetsu",
        room_type="hotel",
        plan_description="Budget hotel with private bathroom option",
        is_property_level_fallback=True,
    )
    assert cls.bathroom_status == BathroomStatus.UNKNOWN

    now = datetime.now(timezone.utc)
    ci, co = date(2027, 1, 3), date(2027, 1, 8)
    cheaper_unk = PlatformOffer(
        provider=PlatformId.AGODA,
        external_id="a1",
        checkin=ci,
        checkout=co,
        nights=5,
        raw_name="Hybrid Hotel Tokyo",
        normalized_name_key=normalize_stay_name("Hybrid Hotel Tokyo"),
        room_type_text="Economy Room",
        is_private_room=True,
        bathroom_status=BathroomStatus.UNKNOWN,
        lat=35.7,
        lon=139.7,
        price=build_price_breakdown(total_price_jpy=20000, nights=5),
        login_context=LoginContext.PUBLIC_API,
        deeplink_url="https://example.com/a",
        fetched_at=now,
    )
    pricier_priv = PlatformOffer(
        provider=PlatformId.BOOKING,
        external_id="b1",
        checkin=ci,
        checkout=co,
        nights=5,
        raw_name="Hybrid Hotel Tokyo",
        normalized_name_key=normalize_stay_name("Hybrid Hotel Tokyo"),
        room_type_text="Superior Room Private Bath",
        is_private_room=True,
        bathroom_status=BathroomStatus.CONFIRMED_PRIVATE,
        lat=35.7,
        lon=139.7,
        price=build_price_breakdown(total_price_jpy=35000, nights=5),
        login_context=LoginContext.PUBLIC_API,
        deeplink_url="https://example.com/b",
        fetched_at=now,
    )
    q = SearchQuery(date_window=DateWindowSpec(range_start=ci, range_end=co, nights=5))
    nb_map = {
        f"{o.provider.value}:{o.external_id}:{ci.isoformat()}": NearbySummary()
        for o in (cheaper_unk, pricier_priv)
    }
    merged = merge_offers_into_stays([cheaper_unk, pricier_priv], nb_map, q)
    assert len(merged) == 1
    assert merged[0].bathroom_status == BathroomStatus.UNKNOWN


def test_flight_matrix_blocks_path_traversal_and_preserves_diff(tmp_path: Path) -> None:
    settings = AppSettings(
        STAYFINDER_CACHE_DB_PATH=tmp_path / "cache.sqlite",
        SERPAPI_API_KEY="dummy-key",
    )
    cache = SQLiteCache(settings.cache_db_path)
    mat_dir = tmp_path / "matrices"
    svc = FlightMatrixService(settings, cache, matrix_dir=mat_dir)

    outside_file = tmp_path / "secret.json"
    outside_file.write_text('{"secret": true}', encoding="utf-8")

    with pytest.raises(ValueError, match="외부 접근 차단"):
        svc.load_matrix(str(outside_file))
    with pytest.raises(ValueError, match="외부 접근 차단"):
        svc.load_matrix("../secret.json")

    snap = asyncio.run(
        svc.build_matrix(
            city="tokyo",
            origin="ICN,GMP",
            range_start=date(2027, 1, 3),
            range_end=date(2027, 1, 9),
            min_nights=5,
            outbound_times="5,11",
            return_times="12,23",
            dry_run=False,
            mock=True,
            use_live_fx=False,
        )
    )
    saved = Path(snap.json_path or "")
    raw = json.loads(saved.read_text(encoding="utf-8"))
    orig_low = raw["outbound_days"]["2027-01-03"]["lowest_price_krw"]
    raw["outbound_days"]["2027-01-03"]["lowest_price_krw"] = orig_low + 10000
    saved.write_text(json.dumps(raw), encoding="utf-8")

    r1 = asyncio.run(
        svc.build_matrix(
            city="tokyo",
            origin="ICN,GMP",
            range_start=date(2027, 1, 3),
            range_end=date(2027, 1, 9),
            min_nights=5,
            outbound_times="5,11",
            return_times="12,23",
            dry_run=False,
            mock=True,
            use_live_fx=False,
        )
    )
    assert r1.outbound_days["2027-01-03"].price_delta_krw == -10000

    # Refresh again with unchanged price -> prior real delta must be preserved
    r2 = asyncio.run(
        svc.build_matrix(
            city="tokyo",
            origin="ICN,GMP",
            range_start=date(2027, 1, 3),
            range_end=date(2027, 1, 9),
            min_nights=5,
            outbound_times="5,11",
            return_times="12,23",
            dry_run=False,
            mock=True,
            use_live_fx=False,
        )
    )
    assert r2.outbound_days["2027-01-03"].price_delta_krw == -10000


def test_airbnb_cache_batch_stub_and_diff_preservation(tmp_path: Path) -> None:
    store = AirbnbMetadataStore(tmp_path / "airbnb")
    ci, co = date(2027, 1, 3), date(2027, 1, 8)
    store.record_search_prices_batch(
        [
            {
                "room_id": "111",
                "checkin": ci,
                "checkout": co,
                "adults": 1,
                "total_price_jpy": 25000,
                "total_price_krw": 200000,
                "per_night_jpy": 5000,
                "per_night_krw": 40000,
                "title": "검색카드 숙소",
                "rating_5": 4.7,
            }
        ]
    )
    # Search-card stub is visible in query_cached_rooms, NOT hydrated as full detail
    rows = store.query_cached_rooms(nights=5)
    assert len(rows) == 1 and rows[0]["source"] == "search_card"
    assert store.hydrate_detail("111", url="u", checkin=ci, checkout=co) is None

    # Save detail, drop price, re-save same dropped price -> delta preserved
    d = AirbnbDetailInspection(
        room_id="111",
        url="u",
        checkin=ci,
        checkout=co,
        nights=5,
        title="상세 숙소",
        bathroom_status=BathroomStatus.UNKNOWN,
        total_price_jpy=24000,
        total_price_krw=190000,
        per_night_jpy=4800,
        per_night_krw=38000,
    )
    assert store.save_detail(d) == -10000
    d2 = d.model_copy(deep=True)
    assert store.save_detail(d2) == -10000

    # No leftover temp files from atomic writes
    assert not list((tmp_path / "airbnb").glob("*.tmp"))


def test_inspect_listings_warns_when_exceeding_five_ids(tmp_path: Path) -> None:
    settings = AppSettings(STAYFINDER_CACHE_DB_PATH=tmp_path / "c.sqlite")
    provider = AirbnbBrowserProvider(
        settings,
        profile_manager=BrowserProfileManager(tmp_path / "prof"),
        allow_interactive_cli_prompt=False,
        metadata_store=AirbnbMetadataStore(tmp_path / "abnb"),
    )
    batch = asyncio.run(
        provider.inspect_listings(
            ["1", "2", "3", "4", "5", "6"],
            checkin=date(2027, 1, 3),
            checkout=date(2027, 1, 8),
            mode=ExecutionMode.LOCAL_PERSONAL,
        )
    )
    assert any("최대 5개 제한" in n and "6" in n for n in batch.notes)


def test_ota_verifier_does_not_double_two_night_half_off_total() -> None:
    # 2-night 50%-off total (¥10,000 vs ¥20,000 ref) in a total selector must stay ¥10,000
    html = '<div data-stid="price-summary-total">¥10,000</div>'
    got = extract_ota_logged_in_total_jpy(
        "hotels", html, nights=2, reference_public_total_jpy=20000
    )
    assert got == 10000


def test_serpapi_hotels_fx_bucket_multi_hub_and_dry_run_detail_cap(tmp_path: Path) -> None:
    settings = AppSettings(
        STAYFINDER_CACHE_DB_PATH=tmp_path / "s.sqlite",
        SERPAPI_API_KEY="dummy",
    )
    cache = SQLiteCache(settings.cache_db_path)
    prov = SerpApiHotelsProvider(settings, cache)
    stay = DateStay(checkin=date(2027, 1, 3), checkout=date(2027, 1, 9), nights=6)

    q_a = SearchQuery(
        date_window=DateWindowSpec(range_start=date(2027, 1, 3), range_end=date(2027, 1, 11), nights=6, smart_top_k_windows=3),
        location=LocationFilter(city="tokyo", priority_hubs=["shinjuku", "shibuya"]),
        room=RoomFilter(max_per_night_krw=60000),
        jpy_to_krw_rate=8.3226,
        detail_top_n=3,
    )
    q_b = q_a.model_copy(update={"jpy_to_krw_rate": 8.3082})

    params_a = prov._build_query_params(q_a, stay)
    params_b = prov._build_query_params(q_b, stay)
    # Multi-hub doesn't cram "Shinjuku Shibuya Tokyo Japan"
    assert params_a["q"] == "Tokyo Japan"
    # Tiny FX drift keeps identical ¥100 bucket -> cache hit!
    assert params_a["max_price"] == params_b["max_price"] == 7300

    svc = StaySearchService(settings=settings, cache=cache, serpapi_provider=prov)
    est = svc.estimate_dry_run(q_a)
    assert est.serpapi_detail_calls_planned == 3  # global cap, NOT 3 * 3


def test_sqlite_prune_expired_and_mcp_hhmm_helper(tmp_path: Path) -> None:
    cache = SQLiteCache(tmp_path / "p.sqlite")
    cache.set("k_old", "ns", {"a": 1}, ttl_seconds=10, now=100.0)
    cache.set("k_new", "ns", {"b": 2}, ttl_seconds=1000, now=100.0)
    assert cache.prune_expired(now=200.0) == 1
    assert cache.has_valid("k_new", now=200.0) is True
    assert cache.has_valid("k_old", now=200.0) is False

    assert mcp_server._hhmm("2027-01-03 08:10") == "08:10"
    assert mcp_server._hhmm("2027-01-03T12:50:00+09:00") == "12:50"
    assert mcp_server._hhmm("09:20") == "09:20"


async def test_mcp_slim_outputs_omit_paths_and_dry_run_estimate_on_live_mock() -> None:
    res = await mcp_server.search_stays(mock=True, dry_run=False)
    assert "dry_run_estimate" not in res
    cached = await mcp_server.query_cached_airbnb()
    assert "metadata_path" not in cached
    assert "prices_path" not in cached
