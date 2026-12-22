"""Unit tests for global Rakuten Travel (`travel.rakuten.com/kor/ko-kr/`) adapter & deeplinks."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from core.cache.sqlite_cache import SQLiteCache
from core.config import AppSettings
from core.models.offer import BathroomStatus
from core.models.query import (
    DateStay,
    DateWindowSpec,
    ExecutionMode,
    LocationFilter,
    PlatformId,
    RoomFilter,
    SearchQuery,
)
from core.providers.deeplinks import (
    build_platform_deeplink,
    build_rakuten_global_search_url,
)
from core.providers.rakuten_global_browser import (
    RakutenGlobalBrowserProvider,
    extract_rakuten_global_from_api_payload,
    extract_rakuten_global_from_dom_cards,
)


def _query(ci: date, co: date) -> SearchQuery:
    return SearchQuery(
        date_window=DateWindowSpec(range_start=ci, range_end=co, nights=(co - ci).days),
        location=LocationFilter(city="tokyo"),
        room=RoomFilter(adults=1),
        mode=ExecutionMode.LOCAL_PERSONAL,
        jpy_to_krw_rate=8.3,
    )


def test_rakuten_global_deeplink_uses_verified_query_params() -> None:
    ci, co = date(2027, 1, 3), date(2027, 1, 8)
    url = build_rakuten_global_search_url("tokyo", "20270103", "20270108", adults=1)
    assert "https://travel.rakuten.com/kor/ko-kr/hotel_list/cnt_japan/sub_tokyo/" in url
    assert "startServiceDate=20270103" in url
    assert "endServiceDate=20270108" in url
    assert "numberOfAdults_1=1" in url
    assert "sortKey=price_low_to_high" in url

    dl = build_platform_deeplink(PlatformId.RAKUTEN, _query(ci, co), DateStay(checkin=ci, checkout=co, nights=5))
    assert dl.url == url


def test_extract_rakuten_global_api_payload_and_bathroom_classification(tmp_path: Path) -> None:
    ci, co = date(2027, 1, 3), date(2027, 1, 8)
    q = _query(ci, co)
    stay = DateStay(checkin=ci, checkout=co, nights=5)
    payload = {
        "total": 2,
        "providers": [
            {
                "id": "10123456929971",
                "name": "호텔 플러스 호스텔 도쿄 아키하바라",
                "pathId": "cnt_japan/sub_tokyo/cty_taito_ward/10123456929971",
                "location": {"lat": 35.6985, "lng": 139.7828},
                "reviewScore": 3.84,
                "totalReviews": 12,
                "nearbyTerminal": {"name": "아사쿠사바시역", "transportation": "도보", "time": 5},
                "features": [{"text": "도미토리"}, {"text": "공용 객실"}],
                "price": {"base": 109576, "total": 93166, "discountRate": 14, "isConsumptionTaxIncluded": True},
            },
            {
                "id": "10123456900004",
                "name": "아파호텔 신주쿠 샘플",
                "pathId": "cnt_japan/sub_tokyo/cty_shinjuku_ward/10123456900004",
                "location": {"lat": 35.6951, "lng": 139.6999},
                "reviewScore": 4.2,
                "totalReviews": 57,
                "nearbyTerminal": {"name": "니시신주쿠역", "transportation": "도보", "time": 3},
                "features": [{"text": "욕실 및 화장실 있음"}, {"text": "더블룸"}, {"text": "금연"}],
                "price": {
                    "base": 280000,
                    "total": 240000,
                    "discountRate": 14,
                    "isConsumptionTaxIncluded": True,
                    "salesPromotions": [
                        {
                            "representativeFeatureName": "SUPER SALE 할인 쿠폰",
                            "acquiredStatus": "notAcquiredByUser",
                            "incentive": {"value": 12000},
                        }
                    ],
                },
            },
        ],
    }

    recs = extract_rakuten_global_from_api_payload(payload, query=q, stay=stay)
    assert len(recs) == 2

    settings = AppSettings(STAYFINDER_CACHE_DB_PATH=tmp_path / "rk.sqlite")
    prov = RakutenGlobalBrowserProvider(settings, SQLiteCache(settings.cache_db_path))
    offers = [o for r in recs for o in prov.normalize(r, q, stay)]

    hostel, apa = offers[0], offers[1]
    assert hostel.is_private_room is False
    assert hostel.bathroom_status == BathroomStatus.SHARED_EXCLUDED
    assert apa.is_private_room is True
    assert apa.bathroom_status == BathroomStatus.CONFIRMED_PRIVATE
    assert apa.price.total_price_krw == 240000
    assert apa.price.per_night_krw == 48000
    assert apa.rating == 8.4
    assert apa.parsed_station_name == "니시신주쿠역"
    assert apa.parsed_station_walk_minutes == 3
    assert "SUPER SALE 할인 쿠폰(-₩12,000 쿠폰)" in apa.plan_description


def test_extract_rakuten_global_from_dom_cards() -> None:
    cards = [
        {
            "href": "https://travel.rakuten.com/kor/ko-kr/hotel_info_item/cnt_japan/sub_tokyo/cty_taito_ward/10123457000971/",
            "text": "A16 호스텔 예약 무료 취소 화장실은 있지만 욕실 없음 히가시니혼바시역에서 차로 1분 3.4 이용 후기 1건 ₩86,715 ~ 객실당 숙박 인원 1명 5박",
        },
        {
            "href": "https://travel.rakuten.com/kor/ko-kr/hotel_info_item/cnt_japan/sub_tokyo/cty_shinjuku_ward/10123456858017/",
            "text": "니시테츠 인 신주쿠 예약 무료 취소 룸 온리 (식사 없음) 욕실 및 화장실 있음 니시신주쿠역에서 도보 2분 4.2 매우 좋음 이용 후기 57건 SUPER SALE ₩245,000 ~ ₩290,000 15% 할인 객실당 숙박 인원 1명 5박",
        },
    ]
    recs = extract_rakuten_global_from_dom_cards(cards)
    assert len(recs) == 2
    assert recs[0]["total_krw"] == 86715
    assert "화장실은 있지만 욕실 없음" in recs[0]["features"]
    assert recs[1]["name"] == "니시테츠 인 신주쿠"
    assert recs[1]["total_krw"] == 245000
    assert recs[1]["station_name"] == "니시신주쿠역"
    assert recs[1]["walk_min"] == 2
    assert recs[1]["rating_5"] == 4.2
    assert recs[1]["review_count"] == 57
    assert "욕실 및 화장실 있음" in recs[1]["features"]
