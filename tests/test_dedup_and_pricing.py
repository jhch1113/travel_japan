"""Unit tests for bilingual stay deduplication, currency normalization, and Tokyo accommodation tax."""

from datetime import date, datetime, timezone

from core.models.offer import (
    BathroomStatus,
    LocationPrecision,
    LoginContext,
    PlatformOffer,
)
from core.models.query import (
    DateWindowSpec,
    PlatformId,
    SearchQuery,
)
from core.models.result import NearbySummary
from core.pipeline.dedup import merge_offers_into_stays, normalize_stay_name
from core.pricing.currency import build_price_breakdown, normalize_to_total_jpy


def _sample_query() -> SearchQuery:
    return SearchQuery(
        date_window=DateWindowSpec(
            range_start=date(2027, 1, 4),
            range_end=date(2027, 1, 8),
            nights=4,
        ),
        jpy_to_krw_rate=9.35,
    )


def test_pricing_normalization_and_tokyo_accommodation_tax() -> None:
    # Per-person per-night 10,500 JPY * 4 nights * 1 adult = 42,000 JPY
    total_jpy = normalize_to_total_jpy(
        10500,
        currency="JPY",
        is_per_night=True,
        is_per_person=True,
        nights=4,
        adults=1,
    )
    assert total_jpy == 42000

    # At 10,500 JPY/night in Tokyo (10,000..14,999 bracket), onsite tax is 100 JPY * 4 = 400 JPY
    pb = build_price_breakdown(
        total_price_jpy=total_jpy,
        nights=4,
        adults=1,
        city="tokyo",
        jpy_to_krw_rate=9.35,
    )
    assert pb.per_night_jpy == 10500
    assert pb.total_price_krw == int(round(42000 * 9.35))
    assert pb.onsite_accommodation_tax_est_jpy == 400
    assert "¥400" in pb.price_basis_label

    # Below 10,000 JPY/night in Tokyo -> 0 JPY onsite tax
    pb_low = build_price_breakdown(
        total_price_jpy=36000,
        nights=4,
        adults=1,
        city="tokyo",
        jpy_to_krw_rate=9.35,
    )
    assert pb_low.onsite_accommodation_tax_est_jpy == 0


def test_bilingual_dedup_merges_same_hotel_and_keeps_airbnb_separate() -> None:
    q = _sample_query()
    now = datetime.now(timezone.utc)
    ci, co = date(2027, 1, 4), date(2027, 1, 8)

    rak_offer = PlatformOffer(
        provider=PlatformId.RAKUTEN,
        external_id="rak_1",
        checkin=ci,
        checkout=co,
        nights=4,
        raw_name="プレミアホテル-CABIN-新宿",
        name_ja="プレミアホテル-CABIN-新宿",
        normalized_name_key=normalize_stay_name(
            "プレミアホテル-CABIN-新宿", "プレミアホテル-CABIN-新宿"
        ),
        room_type_text="シングル",
        is_private_room=True,
        bathroom_status=BathroomStatus.CONFIRMED_PRIVATE,
        lat=35.6974,
        lon=139.7027,
        price=build_price_breakdown(total_price_jpy=42400, nights=4),
        login_context=LoginContext.PUBLIC_API,
        deeplink_url="https://travel.rakuten.co.jp/1",
        fetched_at=now,
    )

    ago_offer = PlatformOffer(
        provider=PlatformId.AGODA,
        external_id="ago_1",
        checkin=ci,
        checkout=co,
        nights=4,
        raw_name="Premier Hotel -CABIN- Shinjuku",
        normalized_name_key=normalize_stay_name("Premier Hotel -CABIN- Shinjuku"),
        room_type_text="Single Room",
        is_private_room=True,
        bathroom_status=BathroomStatus.CONFIRMED_PRIVATE,
        lat=35.6975,
        lon=139.7028,
        price=build_price_breakdown(total_price_jpy=39800, nights=4),
        login_context=LoginContext.PUBLIC_API,
        deeplink_url="https://www.agoda.com/1",
        fetched_at=now,
    )

    # Airbnb at almost identical coordinates, even similar words, MUST NOT merge due to APPROXIMATE precision
    abnb_offer = PlatformOffer(
        provider=PlatformId.AIRBNB,
        external_id="abnb_99",
        checkin=ci,
        checkout=co,
        nights=4,
        raw_name="Premier Shinjuku Cabin Studio",
        normalized_name_key=normalize_stay_name("Premier Shinjuku Cabin Studio"),
        room_type_text="Entire home/apt",
        is_private_room=True,
        bathroom_status=BathroomStatus.CONFIRMED_PRIVATE,
        lat=35.6974,
        lon=139.7027,
        location_precision=LocationPrecision.APPROXIMATE,
        price=build_price_breakdown(
            total_price_jpy=35000, nights=4, cleaning_fee_jpy=4000
        ),
        login_context=LoginContext.PERSONAL_BROWSER_SEARCH,
        deeplink_url="https://www.airbnb.com/rooms/99",
        fetched_at=now,
    )

    nearby_map = {
        f"{o.provider.value}:{o.external_id}:{ci.isoformat()}": NearbySummary(
            priority_hub_matched=True
        )
        for o in (rak_offer, ago_offer, abnb_offer)
    }

    merged = merge_offers_into_stays([rak_offer, ago_offer, abnb_offer], nearby_map, q)
    assert len(merged) == 2

    # First is Airbnb (35,000 JPY), second is merged Premier Hotel CABIN (39,800 JPY best on Agoda vs 42,400 Rakuten)
    assert merged[0].best_provider == PlatformId.AIRBNB
    assert merged[0].location_precision == LocationPrecision.APPROXIMATE

    hotel = merged[1]
    assert hotel.canonical_name == "Premier Hotel -CABIN- Shinjuku"
    assert hotel.canonical_name_ja == "プレミアホテル-CABIN-新宿"
    assert len(hotel.offers) == 2
    assert hotel.best_provider == PlatformId.AGODA
    assert hotel.best_total_jpy == 39800
    assert hotel.max_platform_spread_jpy == 42400 - 39800
