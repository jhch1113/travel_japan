"""Stage 2 unit and integration tests for Rakuten, SerpApi Google Hotels, and Overpass enricher."""

from datetime import date
from pathlib import Path

import httpx
import respx
from pydantic import SecretStr

from core.cache.sqlite_cache import SQLiteCache
from core.config import AppSettings
from core.enrichers.overpass import OverpassEnricher
from core.enrichers.transit import build_baseline_nearby_summary
from core.models.query import (
    DateStay,
    DateWindowSpec,
    PlatformId,
    RoomFilter,
    SearchQuery,
)
from core.providers.rakuten import CLASSIC_VACANT_URL, RakutenProvider
from core.providers.serpapi_hotels import SERPAPI_ENDPOINT, SerpApiHotelsProvider
from core.services.search_service import StaySearchService


@respx.mock
async def test_rakuten_charge_flag_normalization_and_sqlite_cache(tmp_path: Path) -> None:
    settings = AppSettings(
        rakuten_app_id=SecretStr("dummy_rakuten_app"),
        cache_db_path=tmp_path / "rak.sqlite",
    )
    cache = SQLiteCache(settings.cache_db_path)
    provider = RakutenProvider(settings, cache)

    # Test with adults=2 to prove chargeFlag=0 (per-person) multiplies by 2 while chargeFlag=1 (per-room) does not!
    query = SearchQuery(
        date_window=DateWindowSpec(
            range_start=date(2027, 1, 4),
            range_end=date(2027, 1, 8),
            nights=4,
        ),
        room=RoomFilter(adults=2),
    )
    stay = DateStay(checkin=date(2027, 1, 4), checkout=date(2027, 1, 8), nights=4)

    sample_payload = {
        "pagingInfo": {"pageCount": 1},
        "hotels": [
            [
                {
                    "hotelBasicInfo": {
                        "hotelNo": 151234,
                        "hotelName": "プレミアホテル-CABIN-新宿",
                        "latitude": 35.6974,
                        "longitude": 139.7027,
                        "access": "西武新宿駅徒歩2分",
                        "reviewAverage": 4.15,
                        "reviewCount": 820,
                    }
                },
                {
                    "roomInfo": [
                        {
                            "roomBasicInfo": {
                                "roomName": "ダブルルーム（禁煙）",
                                "planName": "ユニットバス完備・素泊まり",
                                "planId": "p_per_person",
                            }
                        },
                        {
                            "dailyCharge": {
                                "rakutenCharge": 6000,
                                "total": 24000,  # 24,000 JPY per person for 4 nights -> 48,000 JPY room total!
                                "chargeFlag": 0,
                            }
                        },
                    ]
                },
                {
                    "roomInfo": [
                        {
                            "roomBasicInfo": {
                                "roomName": "ツインルーム（禁煙）",
                                "planName": "バス・トイレ付",
                                "planId": "p_per_room",
                            }
                        },
                        {
                            "dailyCharge": {
                                "rakutenCharge": 11000,
                                "total": 44000,  # chargeFlag=1 -> already 44,000 JPY room total!
                                "chargeFlag": 1,
                            }
                        },
                    ]
                },
            ]
        ],
    }

    route = respx.get(CLASSIC_VACANT_URL).mock(
        return_value=httpx.Response(200, json=sample_payload)
    )

    offers_first = await provider.search(query, stay)
    assert route.call_count == 1
    assert len(offers_first) == 2

    per_person_offer = next(o for o in offers_first if "p_per_person" in o.external_id)
    per_room_offer = next(o for o in offers_first if "p_per_room" in o.external_id)
    assert per_person_offer.price.total_price_jpy == 48000
    assert per_room_offer.price.total_price_jpy == 44000
    assert per_person_offer.from_cache is False

    # Second call MUST hit SQLite cache (0 extra network calls)
    offers_cached = await provider.search(query, stay)
    assert route.call_count == 1
    assert offers_cached[0].from_cache is True


@respx.mock
async def test_serpapi_ota_extraction_cache_and_dry_run(tmp_path: Path) -> None:
    settings = AppSettings(
        serpapi_api_key=SecretStr("dummy_serp_key"),
        cache_db_path=tmp_path / "serp.sqlite",
    )
    cache = SQLiteCache(settings.cache_db_path)
    provider = SerpApiHotelsProvider(settings, cache)

    query = SearchQuery(
        date_window=DateWindowSpec(
            range_start=date(2027, 1, 4),
            range_end=date(2027, 1, 8),
            nights=4,
            smart_top_k_windows=1,
        )
    )
    stay = DateStay(checkin=date(2027, 1, 4), checkout=date(2027, 1, 8), nights=4)

    serp_payload = {
        "properties": [
            {
                "name": "Premier Hotel -CABIN- Shinjuku",
                "type": "hotel",
                "property_token": "tok_premier_cabin",
                "description": "Modern business hotel with private bathroom in every room",
                "gps_coordinates": {"latitude": 35.69742, "longitude": 139.70273},
                "overall_rating": 4.2,
                "reviews": 1500,
                "nearby_places": [
                    {
                        "name": "Higashi-Shinjuku Station",
                        "transportations": [{"type": "Walking", "duration": "6 min"}],
                    }
                ],
                "featured_prices": [
                    {
                        "source": "Agoda",
                        "link": "https://www.agoda.com/premier-cabin",
                        "rooms": [
                            {
                                "name": "Single Room - Private bathroom",
                                "total_rate": {"extracted_lowest": 38800},
                            }
                        ],
                    },
                    {
                        "source": "Booking.com",
                        "link": "https://www.booking.com/premier-cabin",
                        "total_rate": {"extracted_before_taxes_fees": 37000},
                    },
                    {
                        "source": "Hotels.com",
                        "link": "https://www.hotels.com/premier-cabin",
                        "total_rate": {"extracted_lowest": 41200},
                    },
                ],
            }
        ]
    }

    route = respx.get(SERPAPI_ENDPOINT).mock(
        return_value=httpx.Response(200, json=serp_payload)
    )

    service = StaySearchService(
        settings=settings,
        cache=cache,
        serpapi_provider=provider,
    )

    # Before call: dry_run expects 1 SerpApi call, 0 cache hits
    est_before = service.estimate_dry_run(query)
    assert est_before.serpapi_calls_needed == 1
    assert est_before.serpapi_cache_hits == 0

    offers = await provider.search(query, stay)
    assert route.call_count == 1
    assert len(offers) == 3

    by_plat = {o.provider: o for o in offers}
    assert by_plat[PlatformId.AGODA].price.total_price_jpy == 38800
    assert by_plat[PlatformId.AGODA].price.taxes_and_fees_included is True
    assert by_plat[PlatformId.BOOKING].price.total_price_jpy == 37000
    assert by_plat[PlatformId.BOOKING].price.taxes_and_fees_included is False
    assert "세전" in by_plat[PlatformId.BOOKING].price.price_basis_label
    assert by_plat[PlatformId.HOTELS].price.total_price_jpy == 41200

    # After call: dry_run recognizes cached entry -> 0 SerpApi calls needed, 1 cache hit!
    est_after = service.estimate_dry_run(query)
    assert est_after.serpapi_calls_needed == 0
    assert est_after.serpapi_cache_hits == 1


@respx.mock
async def test_overpass_enricher_quantized_cache_and_smart_pipeline(tmp_path: Path) -> None:
    overpass_url = "https://overpass-api.de/api/interpreter"
    settings = AppSettings(
        rakuten_app_id=SecretStr("rak_id"),
        serpapi_api_key=SecretStr("serp_key"),
        cache_db_path=tmp_path / "pipeline.sqlite",
        overpass_api_url=overpass_url,
    )
    cache = SQLiteCache(settings.cache_db_path)

    # 2 sliding windows: 2027-01-07..11 (holiday weekend, pricey) vs 2027-01-04..08 (weekday, cheap)
    query = SearchQuery(
        date_window=DateWindowSpec(
            range_start=date(2027, 1, 4),
            range_end=date(2027, 1, 9),  # produces 01-04..08 and 01-05..09
            nights=4,
            smart_top_k_windows=1,  # Must pick ONLY the cheaper window for SerpApi!
        )
    )

    def rakuten_side_effect(request: httpx.Request) -> httpx.Response:
        ci = request.url.params.get("checkinDate")
        total_jpy = 36000 if ci == "2027-01-04" else 49000
        return httpx.Response(
            200,
            json={
                "pagingInfo": {"pageCount": 1},
                "hotels": [
                    [
                        {
                            "hotelBasicInfo": {
                                "hotelNo": 168800,
                                "hotelName": "アパホテル〈東新宿 歌舞伎町タワー〉",
                                "latitude": 35.69791,
                                "longitude": 139.70641,
                                "access": "東新宿駅徒歩3分",
                                "reviewAverage": 4.1,
                            }
                        },
                        {
                            "roomInfo": [
                                {
                                    "roomBasicInfo": {
                                        "roomName": "シングル",
                                        "planName": "全室ユニットバス完備",
                                        "planId": "p1",
                                    }
                                },
                                {"dailyCharge": {"total": total_jpy, "chargeFlag": 0}},
                            ]
                        },
                    ]
                ],
            },
        )

    rak_route = respx.get(CLASSIC_VACANT_URL).mock(side_effect=rakuten_side_effect)
    serp_route = respx.get(SERPAPI_ENDPOINT).mock(
        return_value=httpx.Response(
            200,
            json={
                "properties": [
                    {
                        "name": "APA Hotel Higashi-Shinjuku Kabukicho Tower",
                        "type": "hotel",
                        "property_token": "tok_apa",
                        "gps_coordinates": {"latitude": 35.69793, "longitude": 139.70643},
                        "featured_prices": [
                            {
                                "source": "Agoda",
                                "link": "https://www.agoda.com/apa-higashi",
                                "rooms": [
                                    {
                                        "name": "Single Room - En-suite bathroom",
                                        "total_rate": {"extracted_lowest": 34200},
                                    }
                                ],
                            }
                        ],
                    }
                ]
            },
        )
    )
    overpass_route = respx.post(overpass_url).mock(
        return_value=httpx.Response(
            200,
            json={
                "elements": [
                    {
                        "type": "node",
                        "id": 1,
                        "lat": 35.6981,
                        "lon": 139.7066,
                        "tags": {"shop": "convenience", "name": "Lawson Higashi-Shinjuku"},
                    },
                    {
                        "type": "way",
                        "id": 2,
                        "center": {"lat": 35.6985, "lon": 139.7072},
                        "tags": {"shop": "supermarket", "name": "Maruetsu Shinjuku"},
                    },
                    {
                        "type": "node",
                        "id": 3,
                        "lat": 35.6980,
                        "lon": 139.7075,
                        "tags": {"railway": "subway_entrance", "name": "Higashi-Shinjuku Exit A1"},
                    },
                ]
            },
        )
    )

    service = StaySearchService(settings=settings, cache=cache)
    report = await service.search_stays(query)

    # Rakuten scanned BOTH windows (2 calls), SerpApi ONLY called ONCE on the cheaper 2027-01-04 window!
    assert rak_route.call_count == 2
    assert serp_route.call_count == 1
    assert serp_route.calls[0].request.url.params["check_in_date"] == "2027-01-04"

    # Both Rakuten (35.69791, 139.70641) and SerpApi (35.69793, 139.70643) quantize to (35.6979, 139.7064) -> ONLY 1 Overpass call!
    assert overpass_route.call_count == 1

    # Merged into 1 unified property with both Agoda (34,200) and Rakuten (36,000) offers!
    assert len(report.recommended_stays) == 1
    merged = report.recommended_stays[0]
    assert merged.best_provider == PlatformId.AGODA
    assert merged.best_total_jpy == 34200
    assert len(merged.offers) == 2
    assert merged.nearby.convenience_count_within_400m == 1
    assert merged.nearby.supermarket_count_within_400m == 1
    assert merged.nearby.nearest_convenience_or_mart_name == "Lawson Higashi-Shinjuku"
