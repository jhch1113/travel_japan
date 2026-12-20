"""Deterministic MockProvider exercising all 5 platforms and real-world edge cases without API keys."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any

from core.classifiers.room_bath import classify_room_and_bathroom
from core.enrichers.transit import parse_station_walk_text
from core.models.offer import LocationPrecision, LoginContext, PlatformOffer
from core.models.query import DateStay, ExecutionMode, PlatformId, SearchQuery
from core.pipeline.dedup import normalize_stay_name
from core.pricing.currency import build_price_breakdown
from core.providers.base import BaseProvider
from core.models.result import NearbySummary


def _night_multiplier(d: date) -> float:
    """Simulate realistic Japanese hotel pricing surges on weekends & Adult's Day 3-day holiday."""
    # Jan 1-3: Shogatsu New Year tail; Jan 9 (Sat), Jan 10 (Sun), Jan 11 (Mon - Coming of Age Day 成人の日)
    if d in {date(2027, 1, 1), date(2027, 1, 2)}:
        return 1.55
    if d == date(2027, 1, 9):  # Saturday of 3-day weekend
        return 1.50
    if d == date(2027, 1, 10):  # Sunday before Monday holiday
        return 1.42
    if d.weekday() == 4:  # Friday night
        return 1.20
    if d.weekday() == 5:  # Normal Saturday
        return 1.38
    if d == date(2027, 1, 3):  # Jan 3 Sunday evening cools down slightly
        return 1.08
    return 1.00


def _calc_stay_total(base_nightly_jpy: int, stay: DateStay) -> int:
    total = 0.0
    for offset in range(stay.nights):
        night_date = stay.checkin + timedelta(days=offset)
        total += base_nightly_jpy * _night_multiplier(night_date)
    return int(round(total / 100.0) * 100)


MOCK_CATALOG: list[dict[str, Any]] = [
    # 1. Legitimate business hotel with "CABIN" in brand name (must NOT be excluded!)
    {
        "key": "premier_cabin_shinjuku",
        "name_en": "Premier Hotel -CABIN- Shinjuku",
        "name_ja": "プレミアホテル-CABIN-新宿",
        "area": "Shinjuku / Kabukicho",
        "lat": 35.6974,
        "lon": 139.7027,
        "station_text": "西武新宿駅徒歩2分 / 東新宿駅徒歩6分",
        "rating": 8.3,
        "reviews": 1840,
        "mock_nearby": {
            "nearest_station_name": "Seibu-Shinjuku Station",
            "nearest_station_distance_m": 190,
            "station_count_within_800m": 4,
            "convenience_count_within_400m": 9,
            "supermarket_count_within_400m": 2,
            "nearest_convenience_or_mart_name": "7-Eleven Shinjuku Kabukicho 2-chome",
            "nearest_convenience_or_mart_distance_m": 55,
        },
        "offers": [
            {
                "provider": PlatformId.RAKUTEN,
                "id": "rak_151234",
                "name": "プレミアホテル-CABIN-新宿",
                "room": "シングルルーム（禁煙）14平米",
                "plan": "【素泊まり】ユニットバス・シモンズベッド完備",
                "base_nightly": 10600,
                "url": "https://travel.rakuten.co.jp/HOTEL/151234/",
            },
            {
                "provider": PlatformId.AGODA,
                "id": "ago_premier_cabin",
                "name": "Premier Hotel -CABIN- Shinjuku",
                "room": "Single Room - Non-Smoking",
                "plan": "Private bathroom, Free Wi-Fi",
                "base_nightly": 10100,
                "member_nightly": 9400,
                "url": "https://www.agoda.com/premier-hotel-cabin-shinjuku/hotel/tokyo-jp.html",
            },
            {
                "provider": PlatformId.BOOKING,
                "id": "bkg_premier_cabin",
                "name": "Premier Hotel -CABIN- Shinjuku",
                "room": "Single Room",
                "plan": "En-suite bathroom, Air conditioning",
                "base_nightly": 10800,
                "member_nightly": 9720,
                "url": "https://www.booking.com/hotel/jp/premier-cabin-shinjuku.html",
            },
            {
                "provider": PlatformId.HOTELS,
                "id": "htl_premier_cabin",
                "name": "Premier Hotel -CABIN- Shinjuku",
                "room": "Standard Single Room",
                "plan": "Private bathroom",
                "base_nightly": 11000,
                "member_nightly": 9900,
                "url": "https://www.hotels.com/ho523412/premier-hotel-cabin-shinjuku/",
            },
        ],
    },
    # 2. Business hotel with BOTH public bath (大浴場) AND in-room private unit bath
    {
        "key": "apa_higashi_shinjuku",
        "name_en": "APA Hotel Higashi-Shinjuku Kabukicho Tower",
        "name_ja": "アパホテル〈東新宿 歌舞伎町タワー〉",
        "area": "Higashi-Shinjuku",
        "lat": 35.6979,
        "lon": 139.7064,
        "station_text": "東新宿駅徒歩3分",
        "rating": 8.1,
        "reviews": 2410,
        "mock_nearby": {
            "nearest_station_name": "Higashi-Shinjuku Station",
            "nearest_station_distance_m": 210,
            "station_count_within_800m": 3,
            "convenience_count_within_400m": 8,
            "supermarket_count_within_400m": 3,
            "nearest_convenience_or_mart_name": "Lawson Higashi-Shinjuku Ekimae",
            "nearest_convenience_or_mart_distance_m": 70,
        },
        "offers": [
            {
                "provider": PlatformId.RAKUTEN,
                "id": "rak_168800",
                "name": "アパホテル〈東新宿 歌舞伎町タワー〉",
                "room": "スタンダードルーム（1名利用・禁煙）",
                "plan": "大浴殿・露天風呂無料！全室ユニットバス・温水洗浄便座完備",
                "base_nightly": 9200,
                "url": "https://travel.rakuten.co.jp/HOTEL/168800/",
            },
            {
                "provider": PlatformId.BOOKING,
                "id": "bkg_apa_higashi",
                "name": "APA Hotel Higashi-Shinjuku Kabukicho Tower",
                "room": "Standard Single Room",
                "plan": "Private bathroom + Free access to public hot-spring bath",
                "base_nightly": 9500,
                "member_nightly": 8850,
                "url": "https://www.booking.com/hotel/jp/apa-higashi-shinjuku-kabukicho-tower.html",
            },
            {
                "provider": PlatformId.AGODA,
                "id": "ago_apa_higashi",
                "name": "APA Hotel Higashi-Shinjuku Kabukicho Tower",
                "room": "Single Room - Non-Smoking",
                "plan": "En-suite bathroom",
                "base_nightly": 9050,
                "member_nightly": 8600,
                "url": "https://www.agoda.com/apa-hotel-higashi-shinjuku-kabukicho-tower/hotel/tokyo-jp.html",
            },
        ],
    },
    # 3. Sotetsu Fresa Inn Higashi-Shinjuku (ultra convenient station-top budget stay)
    {
        "key": "sotetsu_higashi_shinjuku",
        "name_en": "Sotetsu Fresa Inn Higashi-Shinjuku",
        "name_ja": "相鉄フレッサイン 東新宿駅前",
        "area": "Higashi-Shinjuku",
        "lat": 35.6982,
        "lon": 139.7077,
        "station_text": "東新宿駅B2出口徒歩1分",
        "rating": 8.5,
        "reviews": 1950,
        "mock_nearby": {
            "nearest_station_name": "Higashi-Shinjuku Station (Exit B2)",
            "nearest_station_distance_m": 65,
            "station_count_within_800m": 3,
            "convenience_count_within_400m": 7,
            "supermarket_count_within_400m": 2,
            "nearest_convenience_or_mart_name": "FamilyMart Higashi-Shinjuku",
            "nearest_convenience_or_mart_distance_m": 45,
        },
        "offers": [
            {
                "provider": PlatformId.RAKUTEN,
                "id": "rak_109222",
                "name": "相鉄フレッサイン 東新宿駅前",
                "room": "シングル（禁煙）",
                "plan": "全室バス・トイレ付（ユニットバス）・全館浄水システム",
                "base_nightly": 9800,
                "url": "https://travel.rakuten.co.jp/HOTEL/109222/",
            },
            {
                "provider": PlatformId.HOTELS,
                "id": "htl_sotetsu_higashi",
                "name": "Sotetsu Fresa Inn Higashi-Shinjuku",
                "room": "Standard Single Room, Non-Smoking",
                "plan": "Private bathroom",
                "base_nightly": 9700,
                "member_nightly": 8950,
                "url": "https://www.hotels.com/ho350111/sotetsu-fresa-inn-higashi-shinjuku/",
            },
        ],
    },
    # 4. Shibuya access stay
    {
        "key": "tokyu_stay_shibuya",
        "name_en": "Tokyu Stay Shibuya Shin-Minamiguchi",
        "name_ja": "東急ステイ渋谷 新南口",
        "area": "Shibuya",
        "lat": 35.6548,
        "lon": 139.7051,
        "station_text": "7 min walk from Shibuya Station",
        "rating": 8.6,
        "reviews": 1320,
        "mock_nearby": {
            "nearest_station_name": "Shibuya Station (New South Exit)",
            "nearest_station_distance_m": 420,
            "station_count_within_800m": 2,
            "convenience_count_within_400m": 6,
            "supermarket_count_within_400m": 2,
            "nearest_convenience_or_mart_name": "Lawson Shibuya 3-chome",
            "nearest_convenience_or_mart_distance_m": 90,
        },
        "offers": [
            {
                "provider": PlatformId.RAKUTEN,
                "id": "rak_70411",
                "name": "東急ステイ渋谷 新南口",
                "room": "シングルA（洗濯乾燥機・電子レンジ付）",
                "plan": "専用バスルーム（ユニットバス）完備",
                "base_nightly": 13200,
                "url": "https://travel.rakuten.co.jp/HOTEL/70411/",
            },
            {
                "provider": PlatformId.BOOKING,
                "id": "bkg_tokyu_shibuya",
                "name": "Tokyu Stay Shibuya Shin-Minamiguchi",
                "room": "Single Room with Washer-Dryer",
                "plan": "Private bathroom, kitchenette",
                "base_nightly": 13500,
                "member_nightly": 12400,
                "url": "https://www.booking.com/hotel/jp/tokyu-stay-shibuya-shin-minamiguchi.html",
            },
        ],
    },
    # 5. Non-Shinjuku/Shibuya Tokyo stay within 4 min of Ueno/Inaricho Station (even cheaper!)
    {
        "key": "mystays_ueno_inaricho",
        "name_en": "HOTEL MYSTAYS Ueno Inaricho",
        "name_ja": "ホテルマイステイズ上野稲荷町",
        "area": "Ueno / Taito",
        "lat": 35.7118,
        "lon": 139.7817,
        "station_text": "稲荷町駅徒歩4分",
        "rating": 7.9,
        "reviews": 1580,
        "mock_nearby": {
            "nearest_station_name": "Inaricho Station",
            "nearest_station_distance_m": 280,
            "station_count_within_800m": 3,
            "convenience_count_within_400m": 5,
            "supermarket_count_within_400m": 2,
            "nearest_convenience_or_mart_name": "My Basket Higashi-Ueno",
            "nearest_convenience_or_mart_distance_m": 120,
        },
        "offers": [
            {
                "provider": PlatformId.RAKUTEN,
                "id": "rak_68112",
                "name": "ホテルマイステイズ上野稲荷町",
                "room": "セミダブル（禁煙）",
                "plan": "ユニットバス・ミニキッチン付",
                "base_nightly": 7900,
                "url": "https://travel.rakuten.co.jp/HOTEL/68112/",
            },
            {
                "provider": PlatformId.AGODA,
                "id": "ago_mystays_inaricho",
                "name": "HOTEL MYSTAYS Ueno Inaricho",
                "room": "Standard Semi-Double Non-Smoking",
                "plan": "Private bathroom",
                "base_nightly": 7750,
                "member_nightly": 7300,
                "url": "https://www.agoda.com/hotel-mystays-ueno-inaricho/hotel/tokyo-jp.html",
            },
        ],
    },
    # 6. Capsule hotel -> MUST be excluded (SHARED_EXCLUDED)
    {
        "key": "nine_hours_shinjuku",
        "name_en": "Nine Hours Shinjuku-North",
        "name_ja": "ナインアワーズ新宿ノース",
        "area": "Shin-Okubo / Shinjuku",
        "lat": 35.7012,
        "lon": 139.7003,
        "station_text": "新大久保駅徒歩2分",
        "rating": 8.0,
        "reviews": 2100,
        "mock_nearby": {
            "nearest_station_name": "Shin-Okubo Station",
            "nearest_station_distance_m": 150,
            "station_count_within_800m": 2,
            "convenience_count_within_400m": 6,
            "supermarket_count_within_400m": 1,
            "nearest_convenience_or_mart_name": "7-Eleven Hyakunincho",
            "nearest_convenience_or_mart_distance_m": 50,
        },
        "offers": [
            {
                "provider": PlatformId.BOOKING,
                "id": "bkg_9h_shinjuku",
                "name": "Nine Hours Shinjuku-North",
                "room": "Male Capsule Pod",
                "plan": "Shared bathroom and shared shower lockers",
                "base_nightly": 4600,
                "url": "https://www.booking.com/hotel/jp/nine-hours-shinjuku-north.html",
            },
        ],
    },
    # 7. Private single room in budget inn WITH SHARED BATHROOM -> MUST be excluded (SHARED_EXCLUDED)
    {
        "key": "minami_senju_shared_bath",
        "name_en": "Palace Japan Economy Inn",
        "name_ja": "パレスジャパン",
        "area": "Minami-Senju",
        "lat": 35.7295,
        "lon": 139.7988,
        "station_text": "南千住駅徒歩8分",
        "rating": 7.6,
        "reviews": 890,
        "mock_nearby": {
            "nearest_station_name": "Minami-Senju Station",
            "nearest_station_distance_m": 600,
            "station_count_within_800m": 1,
            "convenience_count_within_400m": 3,
            "supermarket_count_within_400m": 1,
            "nearest_convenience_or_mart_name": "Lawson Minami-Senju",
            "nearest_convenience_or_mart_distance_m": 180,
        },
        "offers": [
            {
                "provider": PlatformId.RAKUTEN,
                "id": "rak_palace_jp",
                "name": "ホテル パレスジャパン",
                "room": "洋室シングル個室（3畳）",
                "plan": "※バス・トイレ共用（24時間コインシャワーあり）",
                "base_nightly": 3900,
                "url": "https://travel.rakuten.co.jp/HOTEL/50001/",
            },
        ],
    },
    # 8. Ambiguous bathroom info -> MUST land in UNKNOWN review list (not main list!)
    {
        "key": "kanda_unknown_bath",
        "name_en": "Business Hotel Kanda Annex",
        "name_ja": "ビジネスホテル神田アネックス",
        "area": "Kanda",
        "lat": 35.6918,
        "lon": 139.7709,
        "station_text": "神田駅徒歩5分",
        "rating": 7.5,
        "reviews": 320,
        "mock_nearby": {
            "nearest_station_name": "Kanda Station",
            "nearest_station_distance_m": 360,
            "station_count_within_800m": 3,
            "convenience_count_within_400m": 6,
            "supermarket_count_within_400m": 1,
            "nearest_convenience_or_mart_name": "FamilyMart Kanda Ekimae",
            "nearest_convenience_or_mart_distance_m": 80,
        },
        "offers": [
            {
                "provider": PlatformId.HOTELS,
                "id": "htl_kanda_annex",
                "name": "Business Hotel Kanda Annex",
                "room": "Economy Single Room",
                "plan": "Room only, Free Wi-Fi",
                "base_nightly": 7200,
                "url": "https://www.hotels.com/ho991122/business-hotel-kanda-annex/",
            },
        ],
    },
    # 9. Too far from station (18 min walk) -> MUST be excluded by location filter
    {
        "key": "far_suburban_stay",
        "name_en": "Suburban Parkside Hotel Tokyo",
        "name_ja": "サバーバンパークサイドホテル",
        "area": "Outskirts",
        "lat": 35.6401,
        "lon": 139.6311,
        "station_text": "最寄駅より徒歩18分",
        "rating": 7.8,
        "reviews": 210,
        "mock_nearby": {
            "nearest_station_name": "Kami-Kitazawa Station",
            "nearest_station_distance_m": 1420,
            "station_count_within_800m": 0,
            "convenience_count_within_400m": 0,
            "supermarket_count_within_400m": 0,
            "nearest_convenience_or_mart_name": None,
            "nearest_convenience_or_mart_distance_m": None,
        },
        "offers": [
            {
                "provider": PlatformId.RAKUTEN,
                "id": "rak_far_999",
                "name": "サバーバンパークサイドホテル",
                "room": "シングルルーム",
                "plan": "ユニットバス完備",
                "base_nightly": 6500,
                "url": "https://travel.rakuten.co.jp/HOTEL/999999/",
            },
        ],
    },
    # 10. Airbnb entire studio (only active in local_personal mode, approximate masked coordinates)
    {
        "key": "airbnb_yoyogi_studio",
        "name_en": "Quiet Modern Studio 4 min to Yoyogi / Shinjuku Walk",
        "name_ja": None,
        "area": "Yoyogi / Shibuya-Shinjuku Border",
        "lat": 35.6833,
        "lon": 139.7018,
        "location_precision": LocationPrecision.APPROXIMATE,
        "station_text": "4 min walk to Yoyogi Station",
        "rating": 4.89,  # 5-point Airbnb scale normalized or kept transparent
        "reviews": 94,
        "mock_nearby": {
            "nearest_station_name": "Yoyogi Station",
            "nearest_station_distance_m": 290,
            "station_count_within_800m": 3,
            "convenience_count_within_400m": 6,
            "supermarket_count_within_400m": 2,
            "nearest_convenience_or_mart_name": "Maruman Store Minami-Shinjuku",
            "nearest_convenience_or_mart_distance_m": 160,
        },
        "offers": [
            {
                "provider": PlatformId.AIRBNB,
                "id": "abnb_88123456",
                "name": "Quiet Modern Studio 4 min to Yoyogi / Shinjuku Walk",
                "room": "Entire rental unit · 1 bed · 1 private bath",
                "plan": "Entire home/apt with dedicated bathroom & kitchen",
                "base_nightly": 7800,
                "cleaning_fee_jpy": 4500,
                "url": "https://www.airbnb.com/rooms/88123456",
            },
        ],
    },
]


class MockProvider(BaseProvider):
    """In-memory mock provider simulating multi-platform search, Overpass data, and login discounts."""

    provider_id = PlatformId.RAKUTEN

    async def search(
        self,
        query: SearchQuery,
        stay: DateStay,
    ) -> list[PlatformOffer]:
        offers: list[PlatformOffer] = []
        for entry in MOCK_CATALOG:
            offers.extend(self.normalize(entry, query, stay))
        return offers

    def normalize(
        self,
        raw_item: dict[str, Any],
        query: SearchQuery,
        stay: DateStay,
    ) -> list[PlatformOffer]:
        now = datetime.now(timezone.utc)
        precision = raw_item.get("location_precision", LocationPrecision.EXACT)
        station_name, walk_min = parse_station_walk_text(raw_item.get("station_text"))

        results: list[PlatformOffer] = []
        for raw_offer in raw_item["offers"]:
            provider: PlatformId = raw_offer["provider"]

            # Airbnb live listing extraction belongs strictly to local_personal mode
            if provider == PlatformId.AIRBNB and query.mode != ExecutionMode.LOCAL_PERSONAL:
                continue

            is_entire_home = provider == PlatformId.AIRBNB
            cls = classify_room_and_bathroom(
                hotel_name=raw_offer["name"],
                room_type=raw_offer["room"],
                plan_description=raw_offer["plan"],
                is_entire_home_filtered=is_entire_home,
            )

            cleaning_fee = raw_offer.get("cleaning_fee_jpy")
            public_total = _calc_stay_total(int(raw_offer["base_nightly"]), stay) + (
                int(cleaning_fee) if cleaning_fee else 0
            )

            price = build_price_breakdown(
                total_price_jpy=public_total,
                nights=stay.nights,
                adults=query.room.adults,
                city=query.location.city,
                jpy_to_krw_rate=query.jpy_to_krw_rate,
                taxes_and_fees_included=True,
                cleaning_fee_jpy=cleaning_fee,
            )

            login_ctx = (
                LoginContext.PERSONAL_BROWSER_SEARCH
                if provider == PlatformId.AIRBNB
                else LoginContext.MOCK
            )

            results.append(
                PlatformOffer(
                    provider=provider,
                    external_id=raw_offer["id"],
                    checkin=stay.checkin,
                    checkout=stay.checkout,
                    nights=stay.nights,
                    raw_name=raw_offer["name"],
                    name_ja=raw_item.get("name_ja"),
                    normalized_name_key=normalize_stay_name(
                        raw_offer["name"], raw_item.get("name_ja")
                    ),
                    room_type_text=raw_offer["room"],
                    plan_description=raw_offer["plan"],
                    is_private_room=cls.is_private_room,
                    bathroom_status=cls.bathroom_status,
                    classification_evidence=cls.evidence,
                    area_name=raw_item.get("area"),
                    lat=raw_item.get("lat"),
                    lon=raw_item.get("lon"),
                    location_precision=precision,
                    station_walk_text=raw_item.get("station_text"),
                    parsed_station_walk_minutes=walk_min,
                    parsed_station_name=station_name,
                    rating=raw_item.get("rating"),
                    review_count=raw_item.get("reviews"),
                    price=price,
                    login_context=login_ctx,
                    deeplink_url=raw_offer["url"],
                    fetched_at=now,
                    from_cache=False,
                )
            )
        return results

    @staticmethod
    def get_mock_nearby(
        offer: PlatformOffer,
        query: SearchQuery,
        base_summary: NearbySummary,
    ) -> NearbySummary:
        """Populate deterministic mock Overpass enrichment for offline testing."""
        for entry in MOCK_CATALOG:
            for raw_off in entry["offers"]:
                if raw_off["id"] == offer.external_id:
                    m = entry["mock_nearby"]
                    st_dist = m["nearest_station_distance_m"]
                    walk_min = (
                        offer.parsed_station_walk_minutes
                        if offer.parsed_station_walk_minutes is not None
                        else max(1, int(round(st_dist * 1.25 / 80.0)))
                    )
                    conv_total = m["convenience_count_within_400m"] + m["supermarket_count_within_400m"]
                    meets_station = (
                        st_dist <= query.location.max_station_distance_m
                        or walk_min <= query.location.max_station_walk_minutes
                    )
                    meets_conv = (
                        conv_total > 0
                        if query.location.require_convenience_or_mart
                        else True
                    )
                    note = base_summary.overpass_note
                    return base_summary.model_copy(
                        update={
                            "nearest_station_name": m["nearest_station_name"],
                            "nearest_station_distance_m": st_dist,
                            "estimated_station_walk_minutes": walk_min,
                            "station_count_within_800m": m["station_count_within_800m"],
                            "convenience_count_within_400m": m["convenience_count_within_400m"],
                            "supermarket_count_within_400m": m["supermarket_count_within_400m"],
                            "nearest_convenience_or_mart_name": m["nearest_convenience_or_mart_name"],
                            "nearest_convenience_or_mart_distance_m": m["nearest_convenience_or_mart_distance_m"],
                            "meets_station_criteria": meets_station,
                            "meets_convenience_criteria": meets_conv,
                            "overpass_enriched": True,
                            "overpass_note": note,
                        }
                    )
        return base_summary

    @staticmethod
    def apply_mock_member_discount(offer: PlatformOffer, query: SearchQuery, stay: DateStay) -> PlatformOffer:
        """Simulate logged-in member discount verification on Top-N OTA candidates in mock+local_personal mode."""
        for entry in MOCK_CATALOG:
            for raw_off in entry["offers"]:
                if raw_off["id"] == offer.external_id and "member_nightly" in raw_off:
                    orig_total = offer.price.total_price_jpy
                    member_total = _calc_stay_total(int(raw_off["member_nightly"]), stay)
                    if member_total < orig_total:
                        new_price = build_price_breakdown(
                            total_price_jpy=member_total,
                            nights=stay.nights,
                            adults=query.room.adults,
                            city=query.location.city,
                            jpy_to_krw_rate=query.jpy_to_krw_rate,
                            taxes_and_fees_included=True,
                            original_public_total_jpy=orig_total,
                        )
                        return offer.model_copy(
                            update={
                                "price": new_price,
                                "login_context": LoginContext.PERSONAL_BROWSER_VERIFIED,
                            }
                        )
        return offer

    async def healthcheck(self) -> dict[str, Any]:
        return {"provider": "mock", "ok": True, "catalog_size": len(MOCK_CATALOG)}
