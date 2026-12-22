"""Tests for the split static-metadata / dynamic-price Airbnb JSON cache."""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from core.browser.profile_manager import BrowserProfileManager
from core.cache.airbnb_cache import AirbnbMetadataStore, make_price_key
from core.config import AppSettings
from core.models.airbnb_detail import AirbnbDetailInspection
from core.models.offer import BathroomStatus
from core.models.query import ExecutionMode
from core.providers.airbnb_browser import AirbnbBrowserProvider

CI = date(2027, 1, 3)
CO = date(2027, 1, 8)


def _detail(room_id: str = "42591421", total_krw: int = 199189, **kw) -> AirbnbDetailInspection:
    base = dict(
        room_id=room_id,
        url=f"https://www.airbnb.co.kr/rooms/{room_id}",
        checkin=CI,
        checkout=CO,
        nights=5,
        title="세이운 하우스 시이나마치역 도보 7분",
        is_entire_home=True,
        bathroom_status=BathroomStatus.CONFIRMED_PRIVATE,
        bathroom_summary="집 전체 단독 사용 + 욕실 1개",
        bathroom_evidence=["욕실 1개"],
        location_area="신주쿠구, 도쿄도, 일본",
        nearest_station_name="시이나마치역",
        nearest_station_walk_min=7,
        lat=35.7217,
        lon=139.6912,
        host_name="Aoko 님",
        rating_5=4.71,
        rating_10=9.42,
        review_count=632,
        total_price_jpy=23975,
        total_price_krw=total_krw,
        per_night_jpy=4795,
        per_night_krw=total_krw // 5,
    )
    base.update(kw)
    return AirbnbDetailInspection(**base)


def test_save_hydrate_and_price_diff(tmp_path: Path) -> None:
    store = AirbnbMetadataStore(tmp_path / "airbnb")
    assert store.save_detail(_detail()) is None  # first snapshot: no diff

    hydrated = store.hydrate_detail("42591421", url="u", checkin=CI, checkout=CO)
    assert hydrated is not None
    assert hydrated.from_cache is True
    assert hydrated.bathroom_status == BathroomStatus.CONFIRMED_PRIVATE
    assert hydrated.nearest_station_walk_min == 7
    assert hydrated.total_price_krw == 199189

    # Different dates -> static metadata reused but no price snapshot -> must re-fetch
    assert store.hydrate_detail("42591421", url="u", checkin=CI, checkout=date(2027, 1, 9)) is None
    assert store.get_static_metadata("42591421") is not None

    # Price drop is detected on re-save
    delta = store.save_detail(_detail(total_krw=189000))
    assert delta == -10189
    drops = store.query_cached_rooms(only_price_drops=True)
    assert len(drops) == 1 and drops[0]["price_delta_krw"] == -10189


def test_ttl_expiry_for_prices_and_metadata(tmp_path: Path) -> None:
    store = AirbnbMetadataStore(tmp_path / "airbnb")
    store.save_detail(_detail())
    old = (datetime.now(timezone.utc) - timedelta(hours=8)).isoformat()
    prices = json.loads(store.prices_path.read_text(encoding="utf-8"))
    prices[make_price_key("42591421", CI, CO, 1)]["cached_at"] = old
    store.prices_path.write_text(json.dumps(prices), encoding="utf-8")

    # Price expired after 6h, static metadata still fresh
    assert store.get_price_snapshot("42591421", CI, CO) is None
    assert store.get_static_metadata("42591421") is not None
    assert store.hydrate_detail("42591421", url="u", checkin=CI, checkout=CO) is None


def test_query_cached_rooms_filters(tmp_path: Path) -> None:
    store = AirbnbMetadataStore(tmp_path / "airbnb")
    store.save_detail(_detail())
    store.save_detail(
        _detail(
            room_id="1660814847061427316",
            total_krw=238055,
            title="사사즈카 K",
            location_area="스기나미구, 도쿄도, 일본",
            rating_5=4.1,
            bathroom_status=BathroomStatus.UNKNOWN,
        )
    )
    assert len(store.query_cached_rooms(nights=5)) == 2
    assert len(store.query_cached_rooms(confirmed_private_only=True)) == 1
    assert len(store.query_cached_rooms(min_rating_5=4.5)) == 1
    assert len(store.query_cached_rooms(max_per_night_krw=45000)) == 1
    assert store.query_cached_rooms(area_contains="스기나미")[0]["room_id"] == "1660814847061427316"
    assert store.query_cached_rooms(checkin="2027-01-04") == []


def test_inspect_listings_returns_cache_without_chrome(tmp_path: Path) -> None:
    settings = AppSettings(STAYFINDER_CACHE_DB_PATH=tmp_path / "cache.sqlite")
    store = AirbnbMetadataStore(tmp_path / "airbnb")
    store.save_detail(_detail())
    # Profile is NOT initialized: a cache hit must still succeed without touching Chrome
    provider = AirbnbBrowserProvider(
        settings,
        profile_manager=BrowserProfileManager(tmp_path / "profiles"),
        allow_interactive_cli_prompt=False,
        metadata_store=store,
    )
    batch = asyncio.run(
        provider.inspect_listings(
            ["42591421"], checkin=CI, checkout=CO, mode=ExecutionMode.LOCAL_PERSONAL
        )
    )
    assert batch.cache_hits == 1
    assert batch.listings[0].status == "ok"
    assert batch.listings[0].from_cache is True
