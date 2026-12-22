"""Regression tests for real-world adapter edge cases, Overpass failover, MCP overrides, and Rich CLI output."""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path

import httpx
import pytest
import respx
from pydantic import SecretStr
from typer.testing import CliRunner

from core.browser.profile_manager import (
    PROVIDER_LOGIN_URLS,
    build_native_login_command,
)
from core.cache.sqlite_cache import SQLiteCache
from core.config import AppSettings
from core.enrichers.overpass import (
    DEFAULT_OVERPASS_API_URL,
    FALLBACK_OVERPASS_API_URLS,
    OverpassEnricher,
)
from core.enrichers.transit import parse_station_walk_text
from core.models.offer import BathroomStatus, LocationPrecision, LoginContext, PlatformOffer
from core.models.query import (
    DateStay,
    DateWindowSpec,
    ExecutionMode,
    PlatformId,
    RoomFilter,
    SearchQuery,
)
from core.models.result import MergedStay, NearbySummary, SearchReport
from core.pricing.currency import build_price_breakdown
from core.providers.airbnb_browser import extract_airbnb_listings_from_html
from core.providers.rakuten import CLASSIC_VACANT_URL, RakutenProvider
from core.providers.serpapi_hotels import SERPAPI_ENDPOINT, SerpApiHotelsProvider
from interfaces.cli import _print_report, app
from interfaces.mcp_server import (
    get_filtered_deeplinks,
    recommend_cheapest_dates,
    search_stays,
)


def test_parse_station_walk_text_handles_exit_numbers() -> None:
    assert parse_station_walk_text("東新宿駅B2出口徒歩1分") == ("東新宿駅", 1)
    assert parse_station_walk_text("新宿駅3番出口より徒歩3分") == ("新宿駅", 3)
    assert parse_station_walk_text("渋谷駅C1出口から徒歩約2分") == ("渋谷駅", 2)


@respx.mock
async def test_overpass_falls_back_to_mirror_on_timeout_and_caches(tmp_path: Path) -> None:
    settings = AppSettings(
        cache_db_path=tmp_path / "ovp_fallback.sqlite",
        overpass_api_url=DEFAULT_OVERPASS_API_URL,
    )
    cache = SQLiteCache(settings.cache_db_path)
    enricher = OverpassEnricher(settings, cache)

    primary_route = respx.post(DEFAULT_OVERPASS_API_URL).mock(
        side_effect=httpx.ReadTimeout("primary overloaded")
    )
    fallback_route = respx.post(FALLBACK_OVERPASS_API_URLS[0]).mock(
        return_value=httpx.Response(
            200,
            json={
                "elements": [
                    {
                        "type": "node",
                        "id": 101,
                        "lat": 35.6983,
                        "lon": 139.7078,
                        "tags": {"shop": "convenience", "name": "FamilyMart"},
                    }
                ]
            },
        )
    )

    elements = await enricher.fetch_pois(35.6982, 139.7077)
    assert primary_route.call_count == 1
    assert fallback_route.call_count == 1
    assert len(elements) == 1

    # Subsequent call must hit SQLite cache (0 extra network calls)
    elements_cached = await enricher.fetch_pois(35.6982, 139.7077)
    assert primary_route.call_count == 1
    assert fallback_route.call_count == 1
    assert len(elements_cached) == 1


@respx.mock
async def test_rakuten_multinight_charges_error_no_cache_and_room_bath_priority(
    tmp_path: Path,
) -> None:
    settings = AppSettings(
        rakuten_app_id=SecretStr("dummy_rak"),
        cache_db_path=tmp_path / "rak_reg.sqlite",
    )
    cache = SQLiteCache(settings.cache_db_path)
    provider = RakutenProvider(settings, cache)
    query = SearchQuery(
        date_window=DateWindowSpec(
            range_start=date(2027, 1, 4),
            range_end=date(2027, 1, 8),
            nights=4,
        ),
        room=RoomFilter(adults=2),
    )
    stay = DateStay(checkin=date(2027, 1, 4), checkout=date(2027, 1, 8), nights=4)

    # 1. Error JSON must NOT be cached and must raise RuntimeError
    respx.get(CLASSIC_VACANT_URL).mock(
        return_value=httpx.Response(
            200,
            json={"error": "wrong_parameter", "error_description": "invalid applicationId"},
        )
    )
    with pytest.raises(RuntimeError, match="Rakuten Travel API error"):
        await provider.search(query, stay)
    assert cache.stats()["total_active"] == 0

    # 2. Multi-night dailyCharge list under one roomBasicInfo should produce ONE offer with summed total,
    #    omitted chargeFlag should default to per-person (x2 adults), and hotelSpecial shared note
    #    must not override room-level ユニットバス付.
    multinight_payload = {
        "pagingInfo": {"pageCount": 1},
        "hotels": [
            [
                {
                    "hotelBasicInfo": {
                        "hotelNo": 777001,
                        "hotelName": "テスト新宿ビジネスホテル",
                        "latitude": 35.695,
                        "longitude": 139.702,
                        "access": "東新宿駅B2出口徒歩1分",
                        "hotelSpecial": "一部客室はバスなし（共用シャワー）ですが新館は快適です",
                    }
                },
                {
                    "roomInfo": [
                        {
                            "roomBasicInfo": {
                                "roomName": "新館ダブル（ユニットバス付・禁煙）",
                                "planName": "素泊まりプラン",
                                "planId": "plan_multi",
                            }
                        },
                        {"dailyCharge": {"stayDate": "2027-01-04", "rakutenCharge": 5000}},
                        {"dailyCharge": {"stayDate": "2027-01-05", "rakutenCharge": 5500}},
                        {"dailyCharge": {"stayDate": "2027-01-06", "rakutenCharge": 6000}},
                        {"dailyCharge": {"stayDate": "2027-01-07", "rakutenCharge": 5500}},
                    ]
                },
            ]
        ],
    }
    respx.get(CLASSIC_VACANT_URL).mock(
        return_value=httpx.Response(200, json=multinight_payload)
    )
    offers = await provider.search(query, stay)
    assert len(offers) == 1
    # (5000 + 5500 + 6000 + 5500) = 22,000 per person * 2 adults = 44,000 JPY
    assert offers[0].price.total_price_jpy == 44000
    assert offers[0].bathroom_status == BathroomStatus.CONFIRMED_PRIVATE
    assert offers[0].parsed_station_name == "東新宿駅"
    assert offers[0].parsed_station_walk_minutes == 1


@respx.mock
async def test_serpapi_error_not_cached_and_link_domain_and_formatted_price_fallback(
    tmp_path: Path,
) -> None:
    settings = AppSettings(
        serpapi_api_key=SecretStr("dummy_serp"),
        cache_db_path=tmp_path / "serp_reg.sqlite",
    )
    cache = SQLiteCache(settings.cache_db_path)
    provider = SerpApiHotelsProvider(settings, cache)
    query = SearchQuery(
        date_window=DateWindowSpec(
            range_start=date(2027, 1, 4),
            range_end=date(2027, 1, 8),
            nights=4,
        )
    )
    stay = DateStay(checkin=date(2027, 1, 4), checkout=date(2027, 1, 8), nights=4)

    # 1. Error JSON must NOT be cached
    respx.get(SERPAPI_ENDPOINT).mock(
        return_value=httpx.Response(
            200, json={"error": "Your account has run out of searches."}
        )
    )
    with pytest.raises(RuntimeError, match="SerpApi error"):
        await provider.search(query, stay)
    assert cache.stats()["total_active"] == 0

    # 2. Missing `source` inferred from `link` domain + formatted `"¥38,400"` string parsed
    respx.get(SERPAPI_ENDPOINT).mock(
        return_value=httpx.Response(
            200,
            json={
                "properties": [
                    {
                        "name": "Hotel Shinjuku Sample",
                        "type": "hotel",
                        "property_token": "tok_fallback",
                        "description": "Private bathroom included",
                        "link": "https://www.booking.com/hotel/jp/sample.html",
                        "total_rate": {"lowest": "¥38,400"},
                    }
                ]
            },
        )
    )
    offers = await provider.search(query, stay)
    assert len(offers) == 1
    assert offers[0].provider == PlatformId.BOOKING
    assert offers[0].price.total_price_jpy == 38400
    # List-level fallback offers (no room/plan breakdown) stay UNKNOWN conservatively
    # so hybrid/shared-bath hotels like Hotel Meigetsu aren't falsely marked confirmed_private.
    assert offers[0].bathroom_status == BathroomStatus.UNKNOWN


def test_airbnb_parser_handles_empty_primary_line_room_category_and_krw_total() -> None:
    deferred_json = {
        "results": [
            {
                "listing": {
                    "id": "555001",
                    "name": "Shibuya Cozy Apt",
                    "roomTypeCategory": "entire_home",
                    "structuredContent": {"primaryLine": []},
                    "bathroomLabel": "1 bath",
                },
                "pricingQuote": {
                    "structuredStayDisplayPrice": {
                        "primaryLine": {"price": "₩88,000"},
                        "secondaryLine": {"price": "총액 ₩336,600"},
                    }
                },
            },
            {
                "listing": {
                    "id": "555002",
                    "name": "Shared Pod Test",
                    "roomTypeCategory": "shared_room",
                },
                "pricingQuote": {"secondaryLine": {"price": "¥20,000 total"}},
            },
        ]
    }
    html = f'<script id="data-deferred-state-0">{json.dumps(deferred_json, ensure_ascii=False)}</script>'
    records = extract_airbnb_listings_from_html(html, jpy_to_krw_rate=9.35, nights=4)
    assert len(records) == 2
    assert records[0]["subtitle"] == "entire_home"
    assert records[0]["total_price_jpy"] == int(round(336600 / 9.35))
    # roomTypeCategory must NOT be clobbered to "Entire home/apt" when structuredContent is missing
    assert records[1]["subtitle"] == "shared_room"


def test_airbnb_parser_dom_cards_korean_krw_text() -> None:
    def card(rid: str, title: str, rating: str, total: str) -> str:
        return (
            '<div data-testid="card-container"><a href="/rooms/%s?adults=1"></a>'
            '<div><div data-testid="listing-card-title">%s</div>'
            '<div>침실 1개</div><span>%s (120)</span>'
            '<div><span>₩72,000</span><span>%s 총액</span></div></div></div>'
        ) % (rid, title, rating, total)

    html = card("111", "Shinjuku Studio", "4.85", "₩360,000") + card(
        "222", "Shibuya Flat", "4.20", "₩600,000"
    )
    recs = extract_airbnb_listings_from_html(html, jpy_to_krw_rate=9.0, nights=6)
    assert [r["room_id"] for r in recs] == ["111", "222"]
    assert recs[0]["title"] == "Shinjuku Studio"
    assert recs[0]["rating"] == 4.85
    assert recs[0]["total_price_jpy"] == 40000
    assert recs[0]["bedrooms_text"] == "침실 1개"
    capped = extract_airbnb_listings_from_html(
        html, jpy_to_krw_rate=9.0, nights=6, max_per_night_jpy=8000
    )
    assert [r["room_id"] for r in capped] == ["111"]


def test_airbnb_parser_real_co_kr_card_text() -> None:
    html = (
        '<div class="x"><div data-testid="card-container" role="group">'
        '<a href="/rooms/1314253938837750852?adults=1"></a>'
        '<div>슈퍼호스트</div><div data-testid="listing-card-title">가쓰시카구의 아파트</div>'
        '<span>평점 4.77점(5점 만점), 후기 87개</span><span>4.77 (87)</span>'
        '<span>침실 1개</span><span>욕실 1개</span><span>총액</span><span>요금 내역 표시</span>'
        '<span>₩509,108</span><span>₩320,864</span>'
        '<span>총액 ₩320,864, 원래 요금 ₩509,108</span></div></div>'
    )
    recs = extract_airbnb_listings_from_html(html, jpy_to_krw_rate=8.3226, nights=6)
    assert len(recs) == 1
    r = recs[0]
    assert r["room_id"] == "1314253938837750852"
    assert r["rating"] == 4.77 and r["review_count"] == 87
    assert r["total_price_jpy"] == int(round(320864 / 8.3226))
    assert r["bath_text"] == "욕실 1개"
    assert "card-container" not in r["subtitle"]


def test_airbnb_parser_skips_alternate_date_cards() -> None:
    def card(rid: str, extra: str) -> str:
        return (
            '<div data-testid="card-container"><a href="/rooms/%s"></a>'
            '<div data-testid="listing-card-title">Flat %s</div>%s'
            '<span>총액 ₩300,000, 원래 요금 ₩400,000</span></div>'
        ) % (rid, rid, extra)

    html = card("1", "") + card("2", "<span>1월 6일~9일</span>") + card(
        "3", "<span>1월 4일~10일</span>"
    )
    recs = extract_airbnb_listings_from_html(html, jpy_to_krw_rate=9.0, nights=6)
    assert [r["room_id"] for r in recs] == ["1", "3"]


async def test_mcp_preset_preservation_override_validation_and_markdown_header(
    tmp_path: Path,
) -> None:
    custom_preset = tmp_path / "osaka_custom.yaml"
    custom_preset.write_text(
        """
preset_name: osaka_custom
date_window:
  range_start: "2027-01-03"
  range_end: "2027-01-12"
  nights: 4
  smart_top_k_windows: 2
location:
  city: "osaka"
  priority_hubs: ["namba"]
room:
  adults: 1
""",
        encoding="utf-8",
    )

    # 1. Calling without `city` or `smart_top_k_windows` must preserve preset values (osaka, top_k=2)
    res_osaka = await recommend_cheapest_dates(preset_path=str(custom_preset), mock=True)
    assert res_osaka["city"] == "osaka"
    assert len(res_osaka["recommended_windows"]) == 2

    # 2. Explicitly passing `city="tokyo"` MUST override preset's `osaka`
    res_tokyo = await recommend_cheapest_dates(
        preset_path=str(custom_preset), city="tokyo", mock=True
    )
    assert res_tokyo["city"] == "tokyo"

    # 3. Trimmed `search_stays` markdown must accurately reflect total vs displayed count
    res_search = await search_stays(mode="public_api", mock=True, max_results=5)
    assert res_search["recommended_count"] == 15
    assert "총 15건 중 상위 5건" in res_search["summary_markdown"]

    # 4. Invalid inputs raise clear ValueError
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        await get_filtered_deeplinks(city="tokyo", checkin="2027/01/04", nights=4)
    with pytest.raises(ValueError, match="nights"):
        await get_filtered_deeplinks(city="tokyo", checkin="2027-01-04", nights=0)


def test_cli_narrow_terminal_no_date_or_url_truncation_and_bracket_escape() -> None:
    runner = CliRunner()

    # 1. 80-col deeplinks must NOT truncate URLs with ellipsis
    res_links = runner.invoke(
        app,
        ["deeplinks", "--city", "tokyo", "--checkin", "2027-01-04", "--nights", "4"],
        env={"COLUMNS": "80"},
    )
    assert res_links.exit_code == 0
    # Reassemble folded third column (URL column) across table rows
    url_chunks: list[str] = []
    for line in res_links.stdout.splitlines():
        if line.startswith("│"):
            parts = line.split("│")
            if len(parts) >= 4:
                url_chunks.append(parts[3].strip())
    joined_urls = "".join(url_chunks)
    assert "roomfacility%3D38" in joined_urls
    assert "min_bathrooms=1" in joined_urls
    assert "sortKey=price_low_to_high" in joined_urls
    assert "…" not in joined_urls

    # 2. 80-col windows must display full check-in and check-out dates (never "2027-01-…")
    res_win = runner.invoke(
        app,
        ["windows", "--preset", "presets/tokyo_2027_jan.yaml", "--mock"],
        env={"COLUMNS": "80"},
    )
    assert res_win.exit_code == 0
    assert "2027-01-04" in res_win.stdout
    assert "2027-01-08" in res_win.stdout
    assert "2027-01-…" not in res_win.stdout

    # 3. Hotel names containing square brackets must not raise Rich MarkupError
    now = datetime.now(timezone.utc)
    q = SearchQuery(
        date_window=DateWindowSpec(
            range_start=date(2027, 1, 4), range_end=date(2027, 1, 8), nights=4
        )
    )
    off = PlatformOffer(
        provider=PlatformId.RAKUTEN,
        external_id="rak_bracket",
        checkin=date(2027, 1, 4),
        checkout=date(2027, 1, 8),
        nights=4,
        raw_name="[NEW OPEN] Shinjuku [Station] Hotel",
        normalized_name_key="new open shinjuku station",
        is_private_room=True,
        bathroom_status=BathroomStatus.CONFIRMED_PRIVATE,
        price=build_price_breakdown(total_price_jpy=32000, nights=4),
        login_context=LoginContext.PUBLIC_API,
        deeplink_url="https://travel.rakuten.co.jp/HOTEL/1/",
        fetched_at=now,
    )
    stay = MergedStay(
        cluster_id="br1",
        canonical_name="[NEW OPEN] Shinjuku [Station] Hotel",
        checkin=date(2027, 1, 4),
        checkout=date(2027, 1, 8),
        nights=4,
        location_precision=LocationPrecision.EXACT,
        bathroom_status=BathroomStatus.CONFIRMED_PRIVATE,
        nearby=NearbySummary(
            nearest_station_name="[JR] Shinjuku Station",
            nearest_station_distance_m=200,
            estimated_station_walk_minutes=3,
            convenience_count_within_400m=4,
        ),
        best_provider=PlatformId.RAKUTEN,
        best_total_jpy=32000,
        best_total_krw=299200,
        best_per_night_jpy=8000,
        best_per_night_krw=74800,
        best_deeplink_url="https://travel.rakuten.co.jp/HOTEL/1/",
        offers=[off],
    )
    report = SearchReport(
        query=q,
        generated_at=now,
        recommended_stays=[stay],
    )
    # Must render without MarkupError
    _print_report(report, limit=5)


def test_native_login_command_has_no_automation_flags(tmp_path: Path) -> None:
    chrome_bin = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    profile_dir = tmp_path / ".browser_profile" / "airbnb"
    cmd = build_native_login_command(chrome_bin, profile_dir, PROVIDER_LOGIN_URLS["airbnb"])

    assert cmd[0] == str(chrome_bin)
    assert f"--user-data-dir={profile_dir.resolve()}" in cmd
    assert cmd[-1] == PROVIDER_LOGIN_URLS["airbnb"]
    # Must never include Playwright/WebDriver automation flags that cause Google SSO to reject manual login
    assert all("enable-automation" not in arg for arg in cmd)
    assert all("AutomationControlled" not in arg for arg in cmd)


def test_classifier_excludes_plural_capsules_dorms_hostels_and_male_only() -> None:
    from core.classifiers.room_bath import classify_room_and_bathroom

    for name, desc in [
        (
            "BASE INN KOMAGOME",
            "Straightforward hostel featuring quirky, colorful wood capsules, plus a shared kitchenette.",
        ),
        ("11Capsules (E JOY INN East Nipoori Branch )", ""),
        ("BEE-HIVE巣鴨 【男性専用・Male Only】", ""),
        ("Base Inn Tabata, Tokyo", "Functional dorms in an unpretentious hostel."),
        ("Edo Tokyo Hostel", ""),
    ]:
        cls = classify_room_and_bathroom(hotel_name=name, plan_description=desc)
        assert cls.is_private_room is False, f"Should exclude {name}"
        assert cls.bathroom_status == BathroomStatus.SHARED_EXCLUDED, f"Should exclude {name}"


@respx.mock
async def test_serpapi_list_fallback_emits_google_hotels_and_prompt_filters(
    tmp_path: Path,
) -> None:
    settings = AppSettings(
        serpapi_api_key=SecretStr("dummy_serp"),
        cache_db_path=tmp_path / "serp_list.sqlite",
    )
    cache = SQLiteCache(settings.cache_db_path)
    provider = SerpApiHotelsProvider(settings, cache)
    query = SearchQuery(
        date_window=DateWindowSpec(
            range_start=date(2027, 1, 4),
            range_end=date(2027, 1, 8),
            nights=4,
        ),
        room=RoomFilter(
            min_rating=8.0,
            max_per_night_krw=65000,
        ),
        jpy_to_krw_rate=9.35,
    )
    stay = DateStay(checkin=date(2027, 1, 4), checkout=date(2027, 1, 8), nights=4)

    route = respx.get(SERPAPI_ENDPOINT).mock(
        return_value=httpx.Response(
            200,
            json={
                "properties": [
                    {
                        "name": "Shinjuku Residence Mansion Studio",
                        "type": "vacation rental",
                        "property_token": "tok_mansion_list",
                        "link": "https://example-mansion.jp/shinjuku",
                        "total_rate": {"extracted_lowest": 24000, "display_price": "JP¥24,000"},
                        "gps_coordinates": {"latitude": 35.6979, "longitude": 139.7064},
                        "overall_rating": 4.2,
                    }
                ]
            },
        )
    )

    offers = await provider.search(query, stay)
    assert route.call_count == 1
    req_params = route.calls[0].request.url.params
    assert req_params.get("rating") == "8"
    assert req_params.get("min_price") == "3500"
    # Rounded UP to nearest ¥100 bucket (6952 -> 7000) to avoid cache busts from tiny FX drift
    assert req_params.get("max_price") == "7000"
    assert "hotel_class" not in req_params  # Must NOT block mansions/apartments/2-star business hotels
    # Default Tokyo query has 2 priority hubs (shinjuku, shibuya); query stays city-wide to avoid starving results
    assert req_params.get("q") == "Tokyo Japan"

    assert len(offers) == 1
    assert offers[0].provider == PlatformId.GOOGLE_HOTELS
    assert offers[0].property_token == "tok_mansion_list"
    assert offers[0].price.total_price_jpy == 24000


def test_default_excludes_dorm_and_guesthouse_but_allows_hotel_mansion_apartment() -> None:
    from core.classifiers.room_bath import classify_room_and_bathroom

    # Guesthouse & hostel excluded by default
    for gh_name in ("Sakura Guesthouse Shinjuku", "東京ゲストハウス", "신주쿠 게스트하우스"):
        cls = classify_room_and_bathroom(
            hotel_name=gh_name,
            room_type="Single Room",
            plan_description="Private bathroom",
        )
        assert cls.is_private_room is False
        assert cls.bathroom_status == BathroomStatus.SHARED_EXCLUDED

        # Allowed if user explicitly relaxes exclude_guesthouses=False
        cls_relaxed = classify_room_and_bathroom(
            hotel_name=gh_name,
            room_type="Single Room",
            plan_description="Private bathroom",
            exclude_guesthouses=False,
        )
        assert cls_relaxed.is_private_room is True
        assert cls_relaxed.bathroom_status == BathroomStatus.CONFIRMED_PRIVATE

    # Business hotel, mansion, apartment hotel, studio ALL allowed by default
    for ok_name, ok_room, ok_plan in [
        ("Shinjuku Modern Mansion 302", "Entire apartment", "Private bathroom"),
        ("東新宿レジデンスマンション", "スタジオ", "ユニットバス完備"),
        ("Business Hotel Shinjuku", "シングルルーム", "バス・トイレ付"),
    ]:
        cls_ok = classify_room_and_bathroom(
            hotel_name=ok_name, room_type=ok_room, plan_description=ok_plan
        )
        assert cls_ok.is_private_room is True
        assert cls_ok.bathroom_status == BathroomStatus.CONFIRMED_PRIVATE


@respx.mock
async def test_serpapi_property_token_detail_breakdown_and_cache(tmp_path: Path) -> None:
    from core.services.search_service import StaySearchService

    settings = AppSettings(
        serpapi_api_key=SecretStr("dummy_serp"),
        cache_db_path=tmp_path / "detail.sqlite",
        overpass_api_url="https://overpass-api.de/api/interpreter",
    )
    cache = SQLiteCache(settings.cache_db_path)

    def serp_router(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("property_token") == "tok_shinjuku_1":
            return httpx.Response(
                200,
                json={
                    "name": "Hotel Shinjuku Mansion",
                    "property_token": "tok_shinjuku_1",
                    "overall_rating": 4.3,
                    "gps_coordinates": {"latitude": 35.6979, "longitude": 139.7064},
                    "featured_prices": [
                        {
                            "source": "Agoda",
                            "link": "https://www.agoda.com/shinjuku-mansion",
                            "rooms": [
                                {
                                    "name": "Studio Room - Private bathroom",
                                    "total_rate": {"extracted_lowest": 24800},
                                }
                            ],
                        },
                        {
                            "source": "Booking.com",
                            "link": "https://www.booking.com/hotel/jp/shinjuku-mansion.html",
                            "rooms": [
                                {
                                    "name": "Standard Studio - En-suite bathroom",
                                    "total_rate": {"extracted_lowest": 26400},
                                }
                            ],
                        },
                    ],
                },
            )
        return httpx.Response(
            200,
            json={
                "properties": [
                    {
                        "name": "Hotel Shinjuku Mansion",
                        "type": "hotel",
                        "property_token": "tok_shinjuku_1",
                        "link": "https://shinjuku-mansion.jp",
                        "overall_rating": 4.3,
                        "gps_coordinates": {"latitude": 35.6979, "longitude": 139.7064},
                        "total_rate": {"extracted_lowest": 25000},
                    }
                ]
            },
        )

    serp_route = respx.get(SERPAPI_ENDPOINT).mock(side_effect=serp_router)
    respx.post("https://overpass-api.de/api/interpreter").mock(
        return_value=httpx.Response(
            200,
            json={
                "elements": [
                    {
                        "type": "node",
                        "id": 1,
                        "lat": 35.6980,
                        "lon": 139.7065,
                        "tags": {"shop": "convenience", "name": "7-Eleven"},
                    },
                    {
                        "type": "node",
                        "id": 2,
                        "lat": 35.6982,
                        "lon": 139.7070,
                        "tags": {"railway": "subway_entrance", "name": "Higashi-Shinjuku"},
                    },
                ]
            },
        )
    )

    q = SearchQuery(
        date_window=DateWindowSpec(
            range_start=date(2027, 1, 4),
            range_end=date(2027, 1, 8),
            nights=4,
            smart_top_k_windows=1,
        ),
        room=RoomFilter(min_rating=8.0, max_per_night_krw=65000),
        detail_top_n=1,
    )
    service = StaySearchService(settings=settings, cache=cache)
    report = await service.search_stays(q)

    # 1 list call + 1 property_token detail call
    assert serp_route.call_count == 2
    assert len(report.recommended_stays) == 1
    stay_res = report.recommended_stays[0]
    assert stay_res.best_provider == PlatformId.AGODA
    assert stay_res.best_total_jpy == 24800
    assert {o.provider for o in stay_res.offers} == {PlatformId.AGODA, PlatformId.BOOKING}

    # Re-run must use 0 extra SerpApi calls (both list and detail cached!)
    report2 = await service.search_stays(q)
    assert serp_route.call_count == 2
    assert len(report2.recommended_stays) == 1


@respx.mock
async def test_live_fx_rate_fetch_cache_and_fallback(tmp_path: Path) -> None:
    from core.pricing.fx_rate import PRIMARY_FX_URL, fetch_live_jpy_to_krw_rate

    cache = SQLiteCache(tmp_path / "fx.sqlite")
    route = respx.get(PRIMARY_FX_URL).mock(
        return_value=httpx.Response(200, json={"rates": {"KRW": 9.4821}})
    )

    rate1, src1 = await fetch_live_jpy_to_krw_rate(cache, fallback_rate=9.35)
    assert rate1 == 9.4821
    assert src1 == "open.er-api.com"
    assert route.call_count == 1

    # Second call hits 24h SQLite cache
    rate2, src2 = await fetch_live_jpy_to_krw_rate(cache, fallback_rate=9.35)
    assert rate2 == 9.4821
    assert "cached" in src2
    assert route.call_count == 1


def test_price_history_tracks_drops_and_ota_krw_extraction(tmp_path: Path) -> None:
    from core.cache.price_history import PriceHistoryStore
    from core.providers.ota_verifier import extract_ota_logged_in_total_jpy

    # 1. KRW logged-in price parsing in OtaLoginVerifier
    booking_krw_html = '<span data-testid="price-and-discounted-price">₩327,250</span>'
    jpy_est = extract_ota_logged_in_total_jpy(
        "booking",
        booking_krw_html,
        nights=4,
        reference_public_total_jpy=38000,
        jpy_to_krw_rate=9.35,
    )
    assert jpy_est == int(round(327250 / 9.35))

    # 2. PriceHistoryStore records first snapshot and detects drop on second snapshot
    store = PriceHistoryStore(tmp_path / "hist.sqlite")
    stay_day1 = MergedStay(
        cluster_id="c_drop_1",
        canonical_name="Shinjuku Business Hotel",
        checkin=date(2027, 1, 4),
        checkout=date(2027, 1, 8),
        nights=4,
        bathroom_status=BathroomStatus.CONFIRMED_PRIVATE,
        nearby=NearbySummary(),
        best_provider=PlatformId.AGODA,
        best_total_jpy=32000,
        best_total_krw=299200,
        best_per_night_jpy=8000,
        best_per_night_krw=74800,
        best_deeplink_url="https://www.agoda.com/1",
        rating=8.4,
    )
    res1 = store.annotate_and_record("tokyo", [stay_day1])
    assert res1[0].previous_best_jpy is None
    assert res1[0].price_change_jpy is None

    stay_day2 = stay_day1.model_copy(
        update={
            "best_total_jpy": 29500,
            "best_total_krw": 275825,
            "best_per_night_jpy": 7375,
            "best_per_night_krw": 68956,
        }
    )
    res2 = store.annotate_and_record("tokyo", [stay_day2])
    assert res2[0].previous_best_jpy == 32000
    assert res2[0].price_change_jpy == -2500

    drops = store.query_latest_summary(city="tokyo", only_drops=True)
    assert len(drops) == 1
    assert drops[0]["price_change_jpy"] == -2500
    assert drops[0]["min_seen_jpy"] == 29500


def test_all_city_presets_load_cleanly() -> None:
    from core.models.query import load_preset_yaml

    presets_dir = Path(__file__).resolve().parents[1] / "presets"
    for filename, expected_city in (
        ("tokyo_2027_jan.yaml", "tokyo"),
        ("osaka_standard.yaml", "osaka"),
        ("kyoto_standard.yaml", "kyoto"),
        ("fukuoka_standard.yaml", "fukuoka"),
        ("sapporo_standard.yaml", "sapporo"),
    ):
        q = load_preset_yaml(presets_dir / filename)
        assert q.location.city == expected_city
        assert q.room.exclude_guesthouses is True
        assert q.room.private_room_only is True
        assert q.room.private_bathroom_only is True



