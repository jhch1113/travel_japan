"""Stage 2 Airbnb local browser adapter (`local_personal` mode only).

Opens a filtered Airbnb search URL ('Entire home/apt' + 'min_bathrooms=1' + JPY total price)
in the user's persistent macOS Chrome profile (`./.browser_profile/airbnb`), checks passively
for any CAPTCHA/verification gates, and extracts listings with `location_precision='approximate'`.
"""

from __future__ import annotations

import calendar
from datetime import date, datetime, timezone
import html as html_lib
import json
import re
from typing import Any

from core.browser.challenge_guard import (
    ChallengeDetectedError,
    guard_page_against_challenge,
)
from core.browser.profile_manager import (
    BrowserProfileManager,
    assert_personal_mode_allowed,
)
from core.cache.airbnb_cache import (
    AirbnbMetadataStore,
    DEFAULT_PRICE_TTL_HOURS,
    DEFAULT_STATIC_TTL_HOURS,
)
from core.classifiers.room_bath import classify_room_and_bathroom
from core.config import AppSettings
from core.models.airbnb_detail import AirbnbDetailInspection, AirbnbInspectionBatch
from core.models.offer import BathroomStatus, LocationPrecision, LoginContext, PlatformOffer
from core.models.query import DateStay, ExecutionMode, PlatformId, SearchQuery
from core.pipeline.dedup import normalize_stay_name
from core.pricing.currency import build_price_breakdown
from core.providers.base import BaseProvider
from core.providers.deeplinks import build_platform_deeplink


_DEFERRED_JSON_RE = re.compile(
    r'<script[^>]+id=["\']data-deferred-state[^"\']*["\'][^>]*>(?P<json>\{.*?\})</script>',
    re.DOTALL | re.IGNORECASE,
)
_YEN_AMOUNT_RE = re.compile(r"[¥￥]\s*([0-9][0-9,]*)")
_KRW_AMOUNT_RE = re.compile(r"[₩￦]\s*([0-9][0-9,]*)")
_RATING_RE = re.compile(r"(?P<rating>[0-4]\.\d{1,2}|5\.0{1,2})\s*(?:\((?P<count>\d+)\))?")


class AirbnbBrowserProvider(BaseProvider):
    """Local Chrome profile adapter for Airbnb entire-home + private-bath listings."""

    provider_id = PlatformId.AIRBNB

    def __init__(
        self,
        settings: AppSettings,
        profile_manager: BrowserProfileManager | None = None,
        allow_interactive_cli_prompt: bool = True,
        metadata_store: AirbnbMetadataStore | None = None,
    ) -> None:
        self.settings = settings
        self.profile_manager = profile_manager or BrowserProfileManager(
            settings.browser_profile_dir
        )
        self.allow_interactive_cli_prompt = allow_interactive_cli_prompt
        self.metadata_store = metadata_store or AirbnbMetadataStore(
            settings.cache_db_path.parent / "airbnb"
        )

    async def search(
        self,
        query: SearchQuery,
        stay: DateStay,
    ) -> list[PlatformOffer]:
        if query.mode != ExecutionMode.LOCAL_PERSONAL:
            return []

        assert_personal_mode_allowed(query.mode)
        if not self.profile_manager.is_profile_initialized("airbnb"):
            return []

        from playwright.async_api import async_playwright

        deeplink = build_platform_deeplink(PlatformId.AIRBNB, query, stay)
        profile_dir = self.profile_manager.ensure_secure_profile_dir("airbnb")

        async with async_playwright() as pw:
            context = await pw.chromium.launch_persistent_context(
                user_data_dir=str(profile_dir),
                channel="chrome",
                headless=False,
                viewport={"width": 1360, "height": 900},
            )
            try:
                page = context.pages[0] if context.pages else await context.new_page()
                await page.goto(
                    deeplink.url, wait_until="domcontentloaded", timeout=45000
                )
                await page.wait_for_timeout(2500)

                await guard_page_against_challenge(
                    page,
                    provider="airbnb",
                    allow_interactive_cli_prompt=self.allow_interactive_cli_prompt,
                )

                html = await page.content()
                max_pn_jpy = self._effective_max_per_night_jpy(query, stay)
                raw_records = extract_airbnb_listings_from_html(
                    html,
                    jpy_to_krw_rate=query.jpy_to_krw_rate,
                    nights=stay.nights,
                    max_per_night_jpy=max_pn_jpy,
                    reference_year=stay.checkin.year,
                )
            finally:
                await context.close()

        # Batch-persist search-card prices + stub metadata once per page (instead of N file rewrites)
        cached_lookup: dict[str, tuple[dict[str, Any] | None, int | None]] = {}
        try:
            batch_records = []
            for rec in raw_records:
                rid = str(rec.get("room_id") or "").strip()
                tj = int(rec.get("total_price_jpy") or 0)
                if not rid or tj <= 0:
                    continue
                price = build_price_breakdown(
                    total_price_jpy=tj,
                    nights=stay.nights,
                    adults=query.room.adults,
                    city=query.location.city,
                    jpy_to_krw_rate=query.jpy_to_krw_rate,
                    taxes_and_fees_included=True,
                    cleaning_fee_jpy=rec.get("cleaning_fee_jpy"),
                )
                r_raw = rec.get("rating")
                rating_5 = (
                    round(float(r_raw) / 2.0, 2)
                    if (r_raw is not None and float(r_raw) > 5.0)
                    else (float(r_raw) if r_raw is not None else None)
                )
                batch_records.append(
                    {
                        "room_id": rid,
                        "checkin": stay.checkin,
                        "checkout": stay.checkout,
                        "adults": query.room.adults,
                        "total_price_jpy": price.total_price_jpy,
                        "total_price_krw": price.total_price_krw,
                        "per_night_jpy": price.per_night_jpy,
                        "per_night_krw": price.per_night_krw,
                        "title": rec.get("title"),
                        "area_name": rec.get("area_name"),
                        "bath_text": rec.get("bath_text"),
                        "rating_5": rating_5,
                        "review_count": rec.get("review_count"),
                        "lat": rec.get("lat"),
                        "lon": rec.get("lon"),
                    }
                )
            cached_lookup = self.metadata_store.record_search_prices_batch(batch_records)
        except Exception:  # noqa: BLE001
            cached_lookup = {}

        offers: list[PlatformOffer] = []
        for rec in raw_records:
            rid = str(rec.get("room_id") or "").strip()
            cached_meta = cached_lookup.get(rid, (None, None))[0]
            enriched_rec = dict(rec)
            if cached_meta is not None:
                enriched_rec["_cached_detail_meta"] = cached_meta
            offers.extend(self.normalize(enriched_rec, query, stay))
        return offers

    @staticmethod
    def _effective_max_per_night_jpy(query: SearchQuery, stay: DateStay) -> int | None:
        limits: list[int] = []
        if query.room.max_per_night_jpy is not None:
            limits.append(query.room.max_per_night_jpy)
        if query.room.max_per_night_krw is not None:
            limits.append(int(round(query.room.max_per_night_krw / query.jpy_to_krw_rate)))
        if query.room.max_total_jpy is not None:
            limits.append(int(round(query.room.max_total_jpy / max(1, stay.nights))))
        if query.room.max_total_krw is not None:
            limits.append(
                int(round((query.room.max_total_krw / query.jpy_to_krw_rate) / max(1, stay.nights)))
            )
        return min(limits) if limits else None

    def normalize(
        self,
        raw_item: dict[str, Any],
        query: SearchQuery,
        stay: DateStay,
    ) -> list[PlatformOffer]:
        now = datetime.now(timezone.utc)
        room_id = str(raw_item.get("room_id") or "").strip()
        title = str(raw_item.get("title") or "").strip()
        total_jpy = int(raw_item.get("total_price_jpy") or 0)
        if not room_id or not title or total_jpy <= 0:
            return []

        subtitle = str(raw_item.get("subtitle") or "Entire home/apt")
        bath_text = str(raw_item.get("bath_text") or "")

        cls = classify_room_and_bathroom(
            hotel_name=title,
            room_type=subtitle,
            plan_description=bath_text,
            is_entire_home_filtered=True,
            exclude_guesthouses=query.room.exclude_guesthouses,
        )

        price = build_price_breakdown(
            total_price_jpy=total_jpy,
            nights=stay.nights,
            adults=query.room.adults,
            city=query.location.city,
            jpy_to_krw_rate=query.jpy_to_krw_rate,
            taxes_and_fees_included=True,
            cleaning_fee_jpy=raw_item.get("cleaning_fee_jpy"),
        )

        lat = raw_item.get("lat")
        lon = raw_item.get("lon")
        area_name = raw_item.get("area_name")
        station_name: str | None = None
        station_walk_min: int | None = None
        bath_status = cls.bathroom_status
        evidence = list(cls.evidence)

        # Enrich from long-term static room metadata cache (if inspected previously)
        # Note: respect cached detail verdict even when it is UNKNOWN (overrides optimistic card filter)
        cached_meta = raw_item.get("_cached_detail_meta")
        if cached_meta is None:
            try:
                cached_meta = self.metadata_store.get_static_metadata(room_id)
                if cached_meta and cached_meta.get("source") == "search_card":
                    cached_meta = None
            except Exception:  # noqa: BLE001
                cached_meta = None
        if isinstance(cached_meta, dict):
            if lat is None and cached_meta.get("lat") is not None:
                lat = cached_meta["lat"]
            if lon is None and cached_meta.get("lon") is not None:
                lon = cached_meta["lon"]
            if not area_name and cached_meta.get("location_area"):
                area_name = str(cached_meta["location_area"])
            if cached_meta.get("nearest_station_name"):
                station_name = str(cached_meta["nearest_station_name"])
            if cached_meta.get("nearest_station_walk_min") is not None:
                station_walk_min = int(cached_meta["nearest_station_walk_min"])
            cached_bath = cached_meta.get("bathroom_status")
            if cached_bath in ("confirmed_private", "shared_excluded", "unknown"):
                bath_status = BathroomStatus(cached_bath)
                evidence.append(f"cached_detail:{cached_bath}")

        raw_rating = raw_item.get("rating")
        rating_10 = (
            round(float(raw_rating) * 2.0, 2)
            if (raw_rating is not None and float(raw_rating) <= 5.0)
            else raw_rating
        )

        url = raw_item.get("url") or (
            f"https://www.airbnb.com/rooms/{room_id}"
            f"?check_in={stay.checkin.isoformat()}&check_out={stay.checkout.isoformat()}&adults={query.room.adults}"
        )

        return [
            PlatformOffer(
                provider=PlatformId.AIRBNB,
                external_id=f"abnb_{room_id}",
                checkin=stay.checkin,
                checkout=stay.checkout,
                nights=stay.nights,
                raw_name=title,
                normalized_name_key=normalize_stay_name(title),
                room_type_text=subtitle,
                plan_description=bath_text or "Airbnb 집 전체 + 수수료·청소비 반영 총액",
                is_private_room=cls.is_private_room,
                bathroom_status=bath_status,
                classification_evidence=evidence,
                area_name=area_name,
                lat=float(lat) if lat is not None else None,
                lon=float(lon) if lon is not None else None,
                parsed_station_name=station_name,
                parsed_station_walk_minutes=station_walk_min,
                # Airbnb masks pre-booking coordinates within an approximate neighborhood circle
                location_precision=LocationPrecision.APPROXIMATE,
                rating=rating_10,
                review_count=raw_item.get("review_count"),
                price=price,
                login_context=LoginContext.PERSONAL_BROWSER_SEARCH,
                deeplink_url=str(url),
                fetched_at=now,
                from_cache=False,
            )
        ]

    async def healthcheck(self) -> dict[str, Any]:
        return {
            "provider": self.provider_id.value,
            "profile_initialized": self.profile_manager.is_profile_initialized("airbnb"),
            "mode_required": ExecutionMode.LOCAL_PERSONAL.value,
        }

    async def inspect_listings(
        self,
        room_ids: list[str],
        *,
        checkin: date,
        checkout: date,
        adults: int = 1,
        jpy_to_krw_rate: float = 9.35,
        mode: ExecutionMode = ExecutionMode.LOCAL_PERSONAL,
        locale: str = "ko",
        use_cache: bool = True,
        force_refresh: bool = False,
        static_ttl_hours: float = DEFAULT_STATIC_TTL_HOURS,
        price_ttl_hours: float = DEFAULT_PRICE_TTL_HOURS,
    ) -> AirbnbInspectionBatch:
        """Open specific Airbnb room detail pages in the user's Chrome profile and extract bathroom/station/host/review facts.

        Uses split local JSON cache (`room_metadata.json` long TTL + `price_snapshots.json` short TTL)
        so cached rooms return immediately without launching Chrome.
        """
        assert_personal_mode_allowed(mode)
        nights = max(1, (checkout - checkin).days)
        all_clean_ids = [
            _normalize_airbnb_room_id(rid)
            for rid in room_ids
            if _normalize_airbnb_room_id(rid)
        ]
        clean_ids = all_clean_ids[:5]

        batch = AirbnbInspectionBatch(
            checkin=checkin,
            checkout=checkout,
            nights=nights,
            adults=adults,
            jpy_to_krw_rate=jpy_to_krw_rate,
        )
        if len(all_clean_ids) > 5:
            batch.notes.append(
                f"최대 5개 제한으로 입력된 {len(all_clean_ids)}개 중 앞 5개만 점검합니다 (제외: {', '.join(all_clean_ids[5:])})."
            )
        if not clean_ids:
            batch.notes.append("검사할 유효한 Airbnb room_id가 없습니다.")
            return batch

        results_by_id: dict[str, AirbnbDetailInspection] = {}
        pending_ids: list[str] = []

        if use_cache and not force_refresh:
            for rid in clean_ids:
                url = build_airbnb_room_url(rid, checkin, checkout, adults, locale=locale)
                cached_item = self.metadata_store.hydrate_detail(
                    rid,
                    url=url,
                    checkin=checkin,
                    checkout=checkout,
                    adults=adults,
                    static_ttl_hours=static_ttl_hours,
                    price_ttl_hours=price_ttl_hours,
                )
                if cached_item is not None:
                    results_by_id[rid] = cached_item
                    batch.cache_hits += 1
                    batch.inspected_count += 1
                else:
                    pending_ids.append(rid)
        else:
            pending_ids = list(clean_ids)

        if not pending_ids:
            batch.listings = [results_by_id[rid] for rid in clean_ids]
            batch.notes.append(
                f"로컬 JSON 캐시 히트 {batch.cache_hits}/{len(clean_ids)}건 — Chrome 실행 없이 즉시 반환했습니다."
            )
            return batch

        if not self.profile_manager.is_profile_initialized("airbnb"):
            batch.notes.append(
                "Airbnb Chrome 프로필이 초기화되지 않았습니다. `uv run stayfinder auth login --provider airbnb`를 먼저 실행하세요."
            )
            for rid in pending_ids:
                results_by_id[rid] = AirbnbDetailInspection(
                    room_id=rid,
                    url=build_airbnb_room_url(rid, checkin, checkout, adults, locale=locale),
                    checkin=checkin,
                    checkout=checkout,
                    nights=nights,
                    status="profile_not_initialized",
                    error_message="airbnb Chrome profile not initialized",
                )
            batch.listings = [results_by_id[rid] for rid in clean_ids if rid in results_by_id]
            return batch

        from playwright.async_api import async_playwright

        profile_dir = self.profile_manager.ensure_secure_profile_dir("airbnb")
        async with async_playwright() as pw:
            context = await pw.chromium.launch_persistent_context(
                user_data_dir=str(profile_dir),
                channel="chrome",
                headless=False,
                viewport={"width": 1360, "height": 900},
            )
            try:
                page = context.pages[0] if context.pages else await context.new_page()
                for rid in pending_ids:
                    url = build_airbnb_room_url(
                        rid, checkin, checkout, adults, locale=locale
                    )
                    try:
                        await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                        try:
                            await page.wait_for_selector("h1", timeout=12000)
                        except Exception:
                            pass
                        await page.wait_for_timeout(2000)

                        await guard_page_against_challenge(
                            page,
                            provider="airbnb",
                            allow_interactive_cli_prompt=self.allow_interactive_cli_prompt,
                        )

                        html = await page.content()
                        detail = extract_airbnb_detail_from_html(
                            html,
                            room_id=rid,
                            url=url,
                            checkin=checkin,
                            checkout=checkout,
                            jpy_to_krw_rate=jpy_to_krw_rate,
                        )
                        if use_cache:
                            delta_krw = self.metadata_store.save_detail(detail, adults=adults)
                            if delta_krw is not None and delta_krw != 0:
                                batch.price_changes.append(
                                    {
                                        "room_id": rid,
                                        "title": detail.title[:40],
                                        "previous_krw": detail.previous_total_krw,
                                        "current_krw": detail.total_price_krw,
                                        "delta_krw": delta_krw,
                                    }
                                )
                        results_by_id[rid] = detail
                        batch.inspected_count += 1
                    except ChallengeDetectedError as exc:
                        batch.paused_challenge = True
                        batch.notes.append(str(exc))
                        results_by_id[rid] = AirbnbDetailInspection(
                            room_id=rid,
                            url=url,
                            checkin=checkin,
                            checkout=checkout,
                            nights=nights,
                            status="paused_challenge",
                            error_message=str(exc),
                        )
                        # Stop immediately on challenge without bypassing
                        break
                    except Exception as exc:  # noqa: BLE001
                        results_by_id[rid] = AirbnbDetailInspection(
                            room_id=rid,
                            url=url,
                            checkin=checkin,
                            checkout=checkout,
                            nights=nights,
                            status="error",
                            error_message=str(exc),
                        )
            finally:
                await context.close()

        batch.listings = [results_by_id[rid] for rid in clean_ids if rid in results_by_id]
        if batch.cache_hits:
            batch.notes.append(
                f"로컬 캐시 히트 {batch.cache_hits}건 / Chrome 신규 점검 {len(pending_ids)}건"
            )
        return batch


def extract_airbnb_listings_from_html(
    html: str,
    *,
    jpy_to_krw_rate: float = 9.35,
    nights: int = 4,
    max_per_night_jpy: int | None = None,
    reference_year: int | None = None,
) -> list[dict[str, Any]]:
    """Pure HTML/JSON parser extracting Airbnb search results (unit-testable without launching Chrome)."""
    results: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    # Strategy 1: Parse embedded `data-deferred-state` JSON blobs
    for match in _DEFERRED_JSON_RE.finditer(html):
        try:
            blob = json.loads(match.group("json"))
        except ValueError:
            continue
        for node in _walk_dicts(blob):
            listing = node.get("listing")
            pricing = node.get("pricingQuote") or node.get("structuredDisplayPrice")
            if not isinstance(listing, dict) or pricing is None:
                continue

            room_id = str(listing.get("id") or "").strip()
            name = str(listing.get("name") or listing.get("title") or "").strip()
            if not room_id or not name or room_id in seen_ids:
                continue

            total_jpy = _parse_airbnb_pricing_node_jpy(
                pricing, jpy_to_krw_rate=jpy_to_krw_rate, nights=nights
            )
            if not total_jpy or total_jpy <= 0:
                continue

            coord = listing.get("coordinate") or {}
            lat = coord.get("latitude")
            lon = coord.get("longitude")

            rating_val = None
            rev_count = None
            avg_loc = str(listing.get("avgRatingLocalized") or "")
            r_match = _RATING_RE.search(avg_loc)
            if r_match:
                rating_val = float(r_match.group("rating"))
                if r_match.group("count"):
                    rev_count = int(r_match.group("count"))
            elif listing.get("avgRating") is not None:
                try:
                    rating_val = float(listing["avgRating"])
                except (TypeError, ValueError):
                    pass

            primary_body = ""
            structured_content = listing.get("structuredContent")
            if isinstance(structured_content, dict):
                primary_line = structured_content.get("primaryLine")
                if (
                    isinstance(primary_line, list)
                    and primary_line
                    and isinstance(primary_line[0], dict)
                ):
                    primary_body = str(primary_line[0].get("body") or "")

            subtitle = str(
                listing.get("roomTypeCategory") or primary_body or "Entire home/apt"
            )
            bath_hint = str(listing.get("bathroomLabel") or "")

            seen_ids.add(room_id)
            results.append(
                {
                    "room_id": room_id,
                    "title": name,
                    "subtitle": subtitle or "Entire home/apt",
                    "bath_text": bath_hint,
                    "area_name": listing.get("neighborhood") or listing.get("city"),
                    "lat": lat,
                    "lon": lon,
                    "rating": rating_val,
                    "review_count": rev_count,
                    "total_price_jpy": total_jpy,
                }
            )

    if results:
        if max_per_night_jpy is not None and nights > 0:
            results = [
                r for r in results if r["total_price_jpy"] / nights <= max_per_night_jpy
            ]
        return results

    # Strategy 2: rendered DOM cards (airbnb.co.kr, ₩ text). Split per card-container.
    results.extend(
        _extract_cards_from_dom(
            html,
            jpy_to_krw_rate=jpy_to_krw_rate,
            nights=nights,
            seen_ids=seen_ids,
            reference_year=reference_year,
        )
    )
    if max_per_night_jpy is not None and nights > 0:
        results = [
            r for r in results if r["total_price_jpy"] / nights <= max_per_night_jpy
        ]
    return results


_CARD_START_RE = re.compile(r'data-testid=["\']card-container["\']', re.IGNORECASE)
_ROOM_LINK_RE = re.compile(r"/rooms/(?:plus/)?(\d+)")
_TITLE_TESTID_RE = re.compile(
    r'data-testid=["\'](?:listing-card-title|listing-card-name)["\'][^>]*>(?P<t>[^<]+)<',
    re.IGNORECASE,
)
_META_NAME_RE = re.compile(
    r'<meta[^>]+itemprop=["\']name["\'][^>]+content=["\'](?P<t>[^"\']+)["\']', re.IGNORECASE
)
_KO_RATING_RE = re.compile(
    r"(?:평점\s*)?(?P<r>[0-5](?:\.\d{1,2})?)\s*(?:점)?\s*(?:\((?P<c>[\d,]+)\)|\(5점 만점\)|후기\s*(?P<c2>[\d,]+)개)"
)
_KO_TOTAL_RE = re.compile(r"[₩￦]\s*([0-9][0-9,]*)\s*(?:총액|총\s*요금|total)", re.IGNORECASE)
_KO_TOTAL_PREFIX_RE = re.compile(r"(?:총액|총\s*요금|total)\s*[₩￦]\s*([0-9][0-9,]*)", re.IGNORECASE)
_KO_DATE_SPAN_RE = re.compile(r"(\d{1,2})월\s*(\d{1,2})일\s*[~\-]\s*(?:(\d{1,2})월\s*)?(\d{1,2})일")
_BEDROOM_RE = re.compile(r"(침실\s*\d+개|원룸|스튜디오|bedrooms?\s*\d+|studio)", re.IGNORECASE)


def _html_to_lines(fragment: str) -> list[str]:
    txt = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", fragment, flags=re.DOTALL | re.IGNORECASE)
    txt = re.sub(r"<[^>]+>", "\n", txt)
    txt = (
        txt.replace("&nbsp;", " ").replace("&amp;", "&").replace("&#x27;", "'")
        .replace("&quot;", '"').replace("&#39;", "'")
    )
    return [ln.strip() for ln in txt.splitlines() if ln.strip()]


def _extract_cards_from_dom(
    html: str,
    *,
    jpy_to_krw_rate: float,
    nights: int,
    seen_ids: set[str],
    reference_year: int | None = None,
) -> list[dict[str, Any]]:
    starts = [m.start() for m in _CARD_START_RE.finditer(html)]
    out: list[dict[str, Any]] = []
    for i, st in enumerate(starts):
        body = html[st : starts[i + 1] if i + 1 < len(starts) else len(html)]
        id_m = _ROOM_LINK_RE.search(body)
        if not id_m:
            continue
        room_id = id_m.group(1)
        if room_id in seen_ids:
            continue
        body = body[body.find(">") + 1 :] if ">" in body else body
        lines = _html_to_lines(body)
        text = " | ".join(lines)

        t_m = _TITLE_TESTID_RE.search(body) or _META_NAME_RE.search(body)
        title = t_m.group("t").strip() if t_m else ""
        if not title:
            title = next(
                (
                    ln for ln in lines
                    if not re.search(r"[₩￦¥￥]|^\d|후기|평점|신규|게스트 선호|슈퍼호스트", ln)
                    and len(ln) > 3
                ),
                f"Airbnb Listing #{room_id}",
            )

        # Unavailable listings show alternative dates ("1월 6일~9일"); totals are for that
        # different stay length, so skip them when the span differs from the searched nights.
        dm = _KO_DATE_SPAN_RE.search(text)
        if dm and nights > 0:
            m1, d1, m2, d2 = int(dm.group(1)), int(dm.group(2)), dm.group(3), int(dm.group(4))
            eff_year = reference_year or date.today().year
            if not m2 or int(m2) == m1:
                span = d2 - d1
            elif 1 <= m1 <= 12:
                days_in_m1 = calendar.monthrange(eff_year, m1)[1]
                span = days_in_m1 - d1 + d2
            else:
                span = d2 + 31 - d1
            if span > 0 and span != nights:
                continue

        total_jpy: int | None = None
        m = _KO_TOTAL_RE.search(text) or _KO_TOTAL_PREFIX_RE.search(text)
        if m:
            total_jpy = int(round(int(m.group(1).replace(",", "")) / jpy_to_krw_rate))
        else:
            total_jpy = _extract_price_text_to_total_jpy(
                text, jpy_to_krw_rate=jpy_to_krw_rate, nights=nights
            )
        if not total_jpy:
            continue

        rating = None
        rev = None
        for ln in lines:
            rm = _KO_RATING_RE.search(ln) or re.fullmatch(r"(?P<r>[0-5]\.\d{1,2})", ln)
            if rm:
                try:
                    val = float(rm.group("r"))
                except ValueError:
                    continue
                if 0 < val <= 5:
                    rating = val
                    gd = rm.groupdict()
                    c = gd.get("c") or gd.get("c2")
                    rev = int(c.replace(",", "")) if c else None
                    break
        if rating is None:
            rm = re.search(r"평점\s*([0-5](?:\.\d{1,2})?)", text)
            if rm:
                rating = float(rm.group(1))

        if rev is None:
            cm = re.search(r"후기\s*([\d,]+)개", text)
            if cm:
                rev = int(cm.group(1).replace(",", ""))
        bath_m = re.search(r"((?:공용\s*|전용\s*)?욕실\s*[\d.]+개)", text)
        bed = _BEDROOM_RE.search(" | ".join(ln for ln in lines if ln != title))
        subs = [ln for ln in lines if ln != title and not re.search(r"[₩￦¥￥]", ln)][:4]
        seen_ids.add(room_id)
        out.append(
            {
                "room_id": room_id,
                "title": title,
                "subtitle": " / ".join(subs) if subs else "Entire home/apt",
                "bath_text": bath_m.group(1) if bath_m else "",
                "bedrooms_text": bed.group(1) if bed else None,
                "rating": rating,
                "review_count": rev,
                "total_price_jpy": total_jpy,
            }
        )
    return out


def _walk_dicts(obj: Any):
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _walk_dicts(v)
    elif isinstance(obj, list):
        for item in obj:
            yield from _walk_dicts(item)


def _parse_airbnb_pricing_node_jpy(
    pricing: Any, *, jpy_to_krw_rate: float, nights: int
) -> int | None:
    text_blob = json.dumps(pricing, ensure_ascii=False)
    # Prefer secondaryLine / explanationData total ("¥35,700 total" / "총액 ¥35,700" / "총 ₩330,000")
    jpy_total_patterns = [
        re.compile(r"[¥￥]\s*([0-9][0-9,]*)\s*(?:total|合計|総計|총액)", re.IGNORECASE),
        re.compile(r"(?:total|合計|総計|총액|총)\s*[¥￥]\s*([0-9][0-9,]*)", re.IGNORECASE),
    ]
    for pat in jpy_total_patterns:
        m = pat.search(text_blob)
        if m:
            return int(m.group(1).replace(",", ""))

    krw_total_patterns = [
        re.compile(r"[₩￦]\s*([0-9][0-9,]*)\s*(?:total|총액)", re.IGNORECASE),
        re.compile(r"(?:total|총액|총)\s*[₩￦]\s*([0-9][0-9,]*)", re.IGNORECASE),
    ]
    for pat in krw_total_patterns:
        m = pat.search(text_blob)
        if m:
            return int(round(int(m.group(1).replace(",", "")) / jpy_to_krw_rate))

    return _extract_price_text_to_total_jpy(
        text_blob, jpy_to_krw_rate=jpy_to_krw_rate, nights=nights
    )


def _extract_price_text_to_total_jpy(
    text: str, *, jpy_to_krw_rate: float, nights: int
) -> int | None:
    yen_matches = [int(m.replace(",", "")) for m in _YEN_AMOUNT_RE.findall(text)]
    if yen_matches:
        # When both nightly (e.g. ¥8,000) and total (e.g. ¥36,500) appear on a multi-night card, largest is stay total
        return max(yen_matches) if nights > 1 else min(yen_matches)

    krw_matches = [int(m.replace(",", "")) for m in _KRW_AMOUNT_RE.findall(text)]
    if krw_matches:
        raw_krw = max(krw_matches) if nights > 1 else min(krw_matches)
        return int(round(raw_krw / jpy_to_krw_rate))

    return None


def _normalize_airbnb_room_id(raw: str) -> str:
    s = str(raw or "").strip()
    m = _ROOM_LINK_RE.search(s)
    if m:
        return m.group(1)
    digits = re.sub(r"\D+", "", s)
    return digits


def build_airbnb_room_url(
    room_id: str,
    checkin: date,
    checkout: date,
    adults: int = 1,
    *,
    locale: str = "ko",
) -> str:
    host = "www.airbnb.co.kr" if locale == "ko" else "www.airbnb.com"
    return (
        f"https://{host}/rooms/{room_id}"
        f"?check_in={checkin.isoformat()}&check_out={checkout.isoformat()}&adults={adults}"
    )


_H1_RE = re.compile(r"<h1[^>]*>(?P<t>.*?)</h1>", re.DOTALL | re.IGNORECASE)
_OG_TITLE_RE = re.compile(
    r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\'](?P<t>[^"\']+)["\']',
    re.IGNORECASE,
)
_SHARED_BATH_DETAIL_RE = re.compile(
    r"(공용\s*욕실|욕실\s*\(?\s*공용\s*\)?|공동\s*욕실|욕실\s*공유|"
    r"shared\s+bath(?:room)?|bath(?:room)?\s*\(?\s*shared\s*\)?|"
    r"共用\s*(?:バス|風呂|シャワー|トイレ)|バス[・/]トイレ共用)",
    re.IGNORECASE,
)
_PRIVATE_BATH_DETAIL_RE = re.compile(
    r"(전용\s*욕실|단독\s*사용\s*욕실|욕실\s*\(?\s*전용\s*\)?|객실\s*내\s*욕실|"
    r"private\s+(?:attached\s+)?bath(?:room)?|en-?suite\s+bath(?:room)?|"
    r"専用\s*(?:バス|風呂|シャワー)|ユニットバス|バス[・/]トイレ付)",
    re.IGNORECASE,
)
_ENTIRE_HOME_DETAIL_RE = re.compile(
    r"(집\s*전체|전체\s*단독\s*사용|아파트\s*전체|콘도\s*전체|임대\s*호실\s*전체|"
    r"entire\s+(?:home|rental\s+unit|apartment|condo|place|loft|studio|guesthouse)|"
    r"まるまる貸切)",
    re.IGNORECASE,
)
_PRIVATE_OR_SHARED_ROOM_RE = re.compile(
    r"(개인실|다인실|호스텔|게스트하우스\s*개인실|private\s+room\s+in|shared\s+room\s+in|個室|シェアルーム)",
    re.IGNORECASE,
)
_BATH_COUNT_DETAIL_RE = re.compile(
    r"(욕실\s*\d+(?:\.\d+)?개|\d+(?:\.\d+)?\s*(?:private\s+|shared\s+)?baths?(?:rooms?)?|バスルーム\s*\d+)",
    re.IGNORECASE,
)
_STATION_WALK_PATTERNS: list[tuple[re.Pattern[str], int, int]] = [
    # (pattern, station_group_idx, minutes_group_idx)
    (
        re.compile(
            r"([가-힣A-Za-z0-9·\-]{1,18}역)\s*(?:에서|까지)?\s*(?:도보|걸어서)\s*(?:약\s*)?(\d{1,2})\s*분"
        ),
        1,
        2,
    ),
    (
        re.compile(
            r"([^\s、。,.\(\)（）\|/]{1,16}駅)\s*(?:から|より|まで)?\s*徒歩\s*(?:約\s*)?(\d{1,2})\s*分"
        ),
        1,
        2,
    ),
    (
        re.compile(
            r"(\d{1,2})\s*(?:min(?:ute)?s?)\s*(?:walk|on\s+foot)?\s*(?:to|from)\s+([A-Za-z0-9\- ]{2,26}Station)",
            re.IGNORECASE,
        ),
        2,
        1,
    ),
    (
        re.compile(
            r"([A-Za-z0-9\- ]{2,26}Station)[^.\n|]{0,20}?(\d{1,2})\s*(?:min(?:ute)?s?)\s*(?:walk|on\s+foot)",
            re.IGNORECASE,
        ),
        1,
        2,
    ),
]
_GENERIC_WALK_RE = re.compile(r"(?:도보|徒歩)\s*(?:약\s*)?(\d{1,2})\s*(?:분|分)")
_HOST_PATTERNS = [
    re.compile(r"호스트\s*[:：]\s*([^\n|·,]{1,40})"),
    re.compile(r"([^\n|·]{1,30})\s*님이\s*호스팅"),
    re.compile(r"Hosted\s+by\s+([^\n|·,]{1,40})", re.IGNORECASE),
    re.compile(r"ホスト\s*[:：]\s*([^\n|·,]{1,40})"),
]
_LOCATION_AREA_RE = re.compile(
    r"([가-힣A-Za-z0-9\- ]+(?:구|시|区|市),\s*(?:도쿄|오사카|교토|후쿠오카|삿포로|Tokyo|Osaka|Kyoto|Fukuoka|Sapporo|東京|大阪|京都|福岡|札幌)[^\n|]{0,20})",
    re.IGNORECASE,
)
_COORD_LAT_LNG_RE = re.compile(
    r'"(?:lat|latitude)"\s*:\s*(3\d\.\d+|4\d\.\d+)[^}]{0,80}"(?:lng|lon|longitude)"\s*:\s*(1[234]\d\.\d+)'
)
_REVIEW_BLOCK_RE = re.compile(
    r'data-review-id=["\'][^"\']+["\'][^>]*>(?P<body>.*?)</(?:div|section|li)>',
    re.DOTALL | re.IGNORECASE,
)


def extract_airbnb_detail_from_html(
    html: str,
    *,
    room_id: str,
    url: str,
    checkin: date,
    checkout: date,
    jpy_to_krw_rate: float = 9.35,
) -> AirbnbDetailInspection:
    """Pure HTML/JSON parser for an Airbnb listing detail page (unit-testable without Chrome)."""
    nights = max(1, (checkout - checkin).days)
    lines = _html_to_lines(html)
    plain_text = "\n".join(lines)

    # 1. Title
    title = ""
    h1_m = _H1_RE.search(html)
    if h1_m:
        title = html_lib.unescape(re.sub(r"<[^>]+>", " ", h1_m.group("t"))).strip()
        title = re.sub(r"\s+", " ", title)
    if not title:
        og_m = _OG_TITLE_RE.search(html)
        if og_m:
            title = html_lib.unescape(og_m.group("t")).strip()
    if not title:
        title = f"Airbnb Listing #{room_id}"

    # 2. Property type & entire home classification
    overview_lines = [
        ln
        for ln in lines
        if any(
            k in ln.lower()
            for k in ("최대 인원", "침실", "욕실", "집 전체", "entire", "bath", "bedroom", "貸切", "개인실")
        )
    ]
    property_type_summary = " · ".join(dict.fromkeys(overview_lines[:4]))[:220]

    has_entire = bool(_ENTIRE_HOME_DETAIL_RE.search(plain_text))
    # Only scan the top overview summary for private/shared room labels so review/description
    # mentions like "호스텔 근처" or "개인실 아님" don't falsely mark an entire home as non-entire.
    overview_probe = property_type_summary or plain_text[:600]
    has_private_or_shared_room = bool(_PRIVATE_OR_SHARED_ROOM_RE.search(overview_probe))
    if has_entire and not has_private_or_shared_room:
        is_entire_home: bool | None = True
    elif has_private_or_shared_room and not has_entire:
        is_entire_home = False
    else:
        is_entire_home = True if has_entire else None

    # 3. Bathroom status & evidence (check mixed private+shared FIRST so branch is reachable)
    bath_evidence: list[str] = []
    shared_m = _SHARED_BATH_DETAIL_RE.search(plain_text)
    private_m = _PRIVATE_BATH_DETAIL_RE.search(plain_text)
    bath_count_m = _BATH_COUNT_DETAIL_RE.search(plain_text)

    for ln in lines:
        if (
            _SHARED_BATH_DETAIL_RE.search(ln)
            or _PRIVATE_BATH_DETAIL_RE.search(ln)
            or _BATH_COUNT_DETAIL_RE.search(ln)
        ):
            clean_ln = ln[:120]
            if clean_ln not in bath_evidence:
                bath_evidence.append(clean_ln)
            if len(bath_evidence) >= 3:
                break

    if shared_m and private_m:
        bath_status = BathroomStatus.UNKNOWN
        bath_summary = f"전용({private_m.group(1)})·공용({shared_m.group(1)}) 혼재 — 직접 확인 필요"
    elif shared_m:
        bath_status = BathroomStatus.SHARED_EXCLUDED
        bath_summary = f"공용 욕실 표현 감지: {shared_m.group(1)}"
    elif private_m:
        bath_status = BathroomStatus.CONFIRMED_PRIVATE
        bath_summary = f"전용 욕실 명시: {private_m.group(1)}"
    elif is_entire_home is True and bath_count_m:
        bath_status = BathroomStatus.CONFIRMED_PRIVATE
        bath_summary = f"집 전체 단독 사용 + {bath_count_m.group(1)}"
    else:
        bath_status = BathroomStatus.UNKNOWN
        bath_summary = bath_count_m.group(1) if bath_count_m else "욕실 전용 여부 문구 미확인"

    # 4. Station walk & location (prioritize title & main content before similar-listings carousels)
    main_text = plain_text
    for cutoff_marker in (
        "비슷한 숙소",
        "근처의 다른 숙소",
        "호스트의 다른 숙소",
        "님의 다른 숙소",
        "Similar listings",
        "More places to stay",
        "Explore other options",
        "에어비앤비 지원",
    ):
        idx = main_text.find(cutoff_marker)
        if idx > 100:
            main_text = main_text[:idx]

    station_snippets: list[str] = []
    nearest_station_name: str | None = None
    nearest_walk_min: int | None = None

    # Scan the listing's own title + main content only (carousels/other listings cut off above)
    for scan_scope in (title, main_text):
        for pat, st_idx, min_idx in _STATION_WALK_PATTERNS:
            for m in pat.finditer(scan_scope):
                st_name = m.group(st_idx).strip()
                mins = int(m.group(min_idx))
                if 1 <= mins <= 45:
                    snippet = m.group(0).strip()
                    if snippet not in station_snippets:
                        station_snippets.append(snippet)
                    if nearest_walk_min is None or mins < nearest_walk_min:
                        nearest_walk_min = mins
                        nearest_station_name = st_name
                if len(station_snippets) >= 6:
                    break

    if nearest_walk_min is None:
        for ln in lines:
            if any(k in ln for k in ("역", "駅", "Station", "지하철", "JR", "지하철역")):
                gm = _GENERIC_WALK_RE.search(ln)
                if gm:
                    mins = int(gm.group(1))
                    if 1 <= mins <= 45:
                        nearest_walk_min = mins
                        station_snippets.append(ln[:100])
                        break

    loc_m = _LOCATION_AREA_RE.search(main_text) or _LOCATION_AREA_RE.search(plain_text)
    location_area = loc_m.group(1).strip() if loc_m else None

    lat: float | None = None
    lon: float | None = None
    coord_m = _COORD_LAT_LNG_RE.search(html)
    if coord_m:
        try:
            lat = float(coord_m.group(1))
            lon = float(coord_m.group(2))
        except ValueError:
            pass

    # 5. Host info
    host_name: str | None = None
    for h_pat in _HOST_PATTERNS:
        hm = h_pat.search(plain_text)
        if hm:
            candidate = hm.group(1).strip(" :·-")
            if candidate and len(candidate) <= 40:
                host_name = candidate
                break
    is_superhost = bool(re.search(r"슈퍼호스트|Superhost|スーパーホスト", plain_text, re.IGNORECASE))
    is_guest_favorite = bool(
        re.search(r"게스트\s*선호|Guest\s*favorite|ゲストチョイス", plain_text, re.IGNORECASE)
    )

    # 6. Rating, review count & review highlights
    rating_5: float | None = None
    review_count: int | None = None
    for ln in lines:
        ko_rm = _KO_RATING_RE.search(ln)
        if ko_rm:
            gd = ko_rm.groupdict()
            r_raw = gd.get("r")
            if r_raw:
                val = float(r_raw)
                if 1.0 <= val <= 5.0:
                    rating_5 = val
                    c_raw = gd.get("c") or gd.get("c2")
                    if c_raw:
                        review_count = int(c_raw.replace(",", ""))
                    break
        # Avoid mistaking "욕실 1.5개" / "1.5 baths" / "침대 1.5" for a star rating
        low_ln = ln.lower()
        has_rating_cue = any(k in low_ln for k in ("평점", "★", "별점", "후기", "review", "rating"))
        has_room_spec = any(k in low_ln for k in ("욕실", "bath", "침실", "침대", "bed"))
        if has_room_spec and not has_rating_cue:
            continue
        rm = _RATING_RE.search(ln)
        if rm:
            gd = rm.groupdict()
            r_raw = gd.get("rating")
            if r_raw:
                val = float(r_raw)
                if (2.5 <= val <= 5.0) or (has_rating_cue and 1.0 <= val <= 5.0):
                    rating_5 = val
                    c_raw = gd.get("count")
                    if c_raw:
                        review_count = int(c_raw.replace(",", ""))
                    break
    if review_count is None:
        cm = re.search(r"(?:후기\s*([\d,]+)개|([\d,]+)\s*reviews?)", plain_text, re.IGNORECASE)
        if cm:
            review_count = int((cm.group(1) or cm.group(2)).replace(",", ""))
    rating_10 = round(rating_5 * 2.0, 2) if rating_5 is not None else None

    review_highlights: list[str] = []
    # 6a. Deferred JSON review comments
    for match in _DEFERRED_JSON_RE.finditer(html):
        try:
            blob = json.loads(match.group("json"))
        except ValueError:
            continue
        for node in _walk_dicts(blob):
            comments = node.get("comments")
            if isinstance(comments, str) and len(comments.strip()) >= 20:
                cleaned = re.sub(r"\s+", " ", comments).strip()[:180]
                if cleaned not in review_highlights:
                    review_highlights.append(cleaned)
                if len(review_highlights) >= 3:
                    break
        if len(review_highlights) >= 3:
            break

    # 6b. DOM review blocks fallback (slice between consecutive `data-review-id` markers
    #     instead of stopping at the first inner `</div>` tag)
    if len(review_highlights) < 3:
        rv_starts = [
            m.start()
            for m in re.finditer(r'data-review-id=["\'][^"\']+["\']', html, re.IGNORECASE)
        ]
        for idx, st in enumerate(rv_starts):
            end = min(rv_starts[idx + 1] if idx + 1 < len(rv_starts) else len(html), st + 2500)
            chunk = html[st:end]
            r_lines = [ln for ln in _html_to_lines(chunk) if len(ln) >= 20]
            if r_lines:
                snippet = max(r_lines, key=len)[:180]
                if snippet not in review_highlights:
                    review_highlights.append(snippet)
            if len(review_highlights) >= 3:
                break

    # 7. Stay total price (scan `main_text` first to avoid footer/carousel amounts)
    total_jpy: int | None = None
    price_text: str | None = None
    m_ko = _KO_TOTAL_RE.search(main_text) or _KO_TOTAL_PREFIX_RE.search(main_text)
    if m_ko:
        krw_val = int(m_ko.group(1).replace(",", ""))
        total_jpy = int(round(krw_val / jpy_to_krw_rate))
        price_text = m_ko.group(0).strip()
    else:
        m_jpy = re.search(
            r"(?:총액|총\s*요금|total|合計)\s*[¥￥]\s*([0-9][0-9,]*)|[¥￥]\s*([0-9][0-9,]*)\s*(?:총액|total|合計)",
            main_text,
            re.IGNORECASE,
        )
        if m_jpy:
            total_jpy = int((m_jpy.group(1) or m_jpy.group(2)).replace(",", ""))
            price_text = m_jpy.group(0).strip()
        else:
            # Restrict fallback to price-context lines inside main_text (never blind max over full HTML)
            price_lines = "\n".join(
                ln
                for ln in main_text.splitlines()
                if re.search(r"(총|합계|요금|박|total|night|合計)", ln, re.IGNORECASE)
                and re.search(r"[₩￦¥￥]", ln)
            )
            if price_lines:
                total_jpy = _extract_price_text_to_total_jpy(
                    price_lines, jpy_to_krw_rate=jpy_to_krw_rate, nights=nights
                )

    total_krw = int(round(total_jpy * jpy_to_krw_rate)) if total_jpy else None
    per_night_jpy = int(round(total_jpy / nights)) if total_jpy else None
    per_night_krw = int(round(total_krw / nights)) if total_krw else None

    return AirbnbDetailInspection(
        room_id=room_id,
        url=url,
        checkin=checkin,
        checkout=checkout,
        nights=nights,
        status="ok",
        title=title,
        property_type_summary=property_type_summary,
        is_entire_home=is_entire_home,
        bathroom_status=bath_status,
        bathroom_summary=bath_summary,
        bathroom_evidence=bath_evidence,
        location_area=location_area,
        nearest_station_name=nearest_station_name,
        nearest_station_walk_min=nearest_walk_min,
        station_walk_snippets=station_snippets,
        lat=lat,
        lon=lon,
        host_name=host_name,
        is_superhost=is_superhost,
        is_guest_favorite=is_guest_favorite,
        rating_5=rating_5,
        rating_10=rating_10,
        review_count=review_count,
        review_highlights=review_highlights,
        total_price_jpy=total_jpy,
        total_price_krw=total_krw,
        per_night_jpy=per_night_jpy,
        per_night_krw=per_night_krw,
        price_text=price_text,
    )
