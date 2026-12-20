"""End-to-end tests of StaySearchService using deterministic MockProvider."""

from pathlib import Path

from core.cache.sqlite_cache import SQLiteCache
from core.config import AppSettings
from core.models.offer import BathroomStatus, LocationPrecision, LoginContext
from core.models.query import ExecutionMode, PlatformId, load_preset_yaml
from core.services.search_service import StaySearchService


async def test_mock_e2e_public_api_vs_local_personal(tmp_path: Path) -> None:
    preset_path = Path(__file__).resolve().parents[1] / "presets" / "tokyo_2027_jan.yaml"
    settings = AppSettings(cache_db_path=tmp_path / "e2e.sqlite")
    service = StaySearchService(settings=settings, cache=SQLiteCache(settings.cache_db_path))

    # 1. Public API Mode (--mock)
    q_public = load_preset_yaml(
        preset_path,
        mode=ExecutionMode.PUBLIC_API,
        mock=True,
    )
    report_pub = await service.search_stays(q_public)

    assert len(report_pub.windows) == 6
    assert sum(1 for w in report_pub.windows if w.selected_for_deep_search) == 3
    assert report_pub.excluded_shared_count > 0
    assert report_pub.excluded_location_count > 0

    # No shared bathroom or capsule stays in recommended_stays
    for stay in report_pub.recommended_stays:
        assert stay.bathroom_status == BathroomStatus.CONFIRMED_PRIVATE
        assert stay.nearby.meets_station_criteria is True
        assert stay.nearby.meets_convenience_criteria is True
        # In public_api mode, Airbnb browser listings must NOT appear
        assert all(o.provider != PlatformId.AIRBNB for o in stay.offers)

    # Premier Hotel -CABIN- Shinjuku must be present and merged across 4 platforms
    premier_matches = [
        s for s in report_pub.recommended_stays if "Premier Hotel -CABIN-" in s.canonical_name
    ]
    assert len(premier_matches) == 3  # Present in each of the 3 selected windows
    assert len(premier_matches[0].offers) == 4

    # Business Hotel Kanda Annex (unknown bath) lands in review_unknown_bathroom_stays
    assert any(
        "Kanda Annex" in s.canonical_name
        for s in report_pub.review_unknown_bathroom_stays
    )
    assert not any(
        "Kanda Annex" in s.canonical_name for s in report_pub.recommended_stays
    )

    # Filtered deeplinks ARE still generated for all 5 platforms including Airbnb in public_api mode
    assert any(d.provider == PlatformId.AIRBNB for d in report_pub.deeplinks)

    # 2. Local Personal Mode (--mock): includes Airbnb approximate listing + logged-in member discounts
    q_personal = load_preset_yaml(
        preset_path,
        mode=ExecutionMode.LOCAL_PERSONAL,
        mock=True,
    )
    report_per = await service.search_stays(q_personal)

    airbnb_stays = [
        s for s in report_per.recommended_stays if s.best_provider == PlatformId.AIRBNB
    ]
    assert len(airbnb_stays) == 3
    assert airbnb_stays[0].location_precision == LocationPrecision.APPROXIMATE
    assert airbnb_stays[0].offers[0].price.cleaning_fee_jpy == 4500

    # Premier Hotel CABIN should now reflect logged-in member discount (lower than public_api price)
    premier_pub_jan4 = next(
        s for s in premier_matches if s.checkin.isoformat() == "2027-01-04"
    )
    premier_per_jan4 = next(
        s
        for s in report_per.recommended_stays
        if "Premier Hotel -CABIN-" in s.canonical_name
        and s.checkin.isoformat() == "2027-01-04"
    )
    assert premier_per_jan4.best_total_jpy < premier_pub_jan4.best_total_jpy
    assert any(
        o.login_context == LoginContext.PERSONAL_BROWSER_VERIFIED
        and o.price.member_discount_jpy > 0
        for o in premier_per_jan4.offers
    )
