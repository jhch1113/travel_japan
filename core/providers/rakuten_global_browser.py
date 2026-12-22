"""Global Rakuten Travel (`travel.rakuten.com/kor/ko-kr/`) browser adapter.

Why this exists:
- Rakuten Japan's developer API (`webservice.rakuten.co.jp`) is geo-blocked in some regions,
  whereas Rakuten Travel's official global Korean site (`travel.rakuten.com/kor/ko-kr/`) works
  directly in a normal Chrome browser with full KRW tax-inclusive multi-night totals, coupon
  discounts, exact coordinates, station walk minutes, and room-level bathroom labels
  (e.g., `"욕실 및 화장실 있음"`, `"화장실은 있지만 욕실 없음"`, `"캡슐룸"`).
- Opens the sanctioned URL with `startServiceDate`, `endServiceDate`, `numberOfAdults_1`,
  `numberOfUnits=1`, `sortKey=price_low_to_high` in Chrome (reusing the `rakuten` profile when
  initialized for member coupons/rates), passively inspects the rendered DOM and the page's own
  loaded summary JSON, and immediately pauses if any CAPTCHA/verification gate is detected.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from typing import Any

from core.browser.challenge_guard import (
    ChallengeDetectedError,
    guard_page_against_challenge,
)
from core.browser.profile_manager import (
    BrowserProfileManager,
    assert_personal_mode_allowed,
)
from core.cache.sqlite_cache import SQLiteCache, make_cache_key
from core.classifiers.room_bath import classify_room_and_bathroom
from core.config import AppSettings
from core.models.offer import (
    BathroomStatus,
    LocationPrecision,
    LoginContext,
    PlatformOffer,
)
from core.models.query import DateStay, ExecutionMode, PlatformId, SearchQuery
from core.pipeline.dedup import normalize_stay_name
from core.pricing.currency import build_price_breakdown
from core.providers.base import BaseProvider
from core.providers.deeplinks import (
    RAKUTEN_GLOBAL_CITY_PATHS,
    build_rakuten_global_search_url,
)

# Rakuten global Korean site specific bathroom/room signals
_RAKUTEN_PRIVATE_BATH_RE = re.compile(
    r"(욕실\s*및\s*화장실\s*있음|전용\s*욕실|객실\s*내\s*욕실|유닛\s*바스)",
    re.IGNORECASE,
)
_RAKUTEN_NO_BATH_OR_SHARED_RE = re.compile(
    r"(화장실은\s*있지만\s*욕실\s*없음|욕실\s*없음|공용\s*욕실|공용\s*샤워|공용\s*객실|도미토리|캡슐룸|캡슐\s*호텔|호스텔)",
    re.IGNORECASE,
)
_KRW_PRICE_RE = re.compile(r"[₩￦]\s*([0-9][0-9,]*)")
_WALK_MIN_RE = re.compile(r"([가-힣A-Za-z0-9·\-]{1,20}역)\s*(?:에서|까지)?\s*도보\s*(\d{1,2})\s*분")
_REVIEWS_COUNT_RE = re.compile(r"이용\s*후기\s*([\d,]+)\s*건")
_HOTEL_HREF_RE = re.compile(
    r"(https?://travel\.rakuten\.com)?(/kor/ko-kr/hotel_info_item/[^?#\"'\s]+)",
    re.IGNORECASE,
)


def _classify_rakuten_global_features(
    name: str, feature_texts: list[str], *, exclude_guesthouses: bool = True
) -> tuple[bool, BathroomStatus, list[str]]:
    """Classify Rakuten global Korean hotel features + name conservatively."""
    joined = " | ".join(feature_texts)
    evidence: list[str] = []

    if _RAKUTEN_NO_BATH_OR_SHARED_RE.search(name) or _RAKUTEN_NO_BATH_OR_SHARED_RE.search(joined):
        m = _RAKUTEN_NO_BATH_OR_SHARED_RE.search(f"{name} | {joined}")
        hit = m.group(1) if m else "shared_or_capsule"
        evidence.append(f"rakuten_ko:{hit}")
        return False, BathroomStatus.SHARED_EXCLUDED, evidence

    base = classify_room_and_bathroom(
        hotel_name=name,
        room_type=joined,
        plan_description="",
        exclude_guesthouses=exclude_guesthouses,
    )
    if not base.is_private_room or base.bathroom_status == BathroomStatus.SHARED_EXCLUDED:
        return base.is_private_room, base.bathroom_status, list(base.evidence)

    if _RAKUTEN_PRIVATE_BATH_RE.search(joined):
        evidence.append("rakuten_ko:욕실 및 화장실 있음")
        return True, BathroomStatus.CONFIRMED_PRIVATE, evidence

    return base.is_private_room, base.bathroom_status, list(base.evidence)


def extract_rakuten_global_from_api_payload(
    payload: dict[str, Any],
    *,
    query: SearchQuery,
    stay: DateStay,
    locale_path: str = "kor/ko-kr",
    from_cache: bool = False,
) -> list[dict[str, Any]]:
    """Pure parser for Rakuten global `provider-summaries` JSON loaded by the browser page."""
    providers = payload.get("providers") or []
    if not isinstance(providers, list):
        return []

    out: list[dict[str, Any]] = []
    for item in providers:
        if not isinstance(item, dict):
            continue
        pid = str(item.get("id") or "").strip()
        name = str(item.get("name") or "").strip()
        if not pid or not name:
            continue

        price_obj = item.get("price") or {}
        total_krw_raw = price_obj.get("total") or price_obj.get("base")
        if not total_krw_raw:
            continue
        try:
            total_krw = int(round(float(total_krw_raw)))
        except (TypeError, ValueError):
            continue
        if total_krw <= 0:
            continue

        features_raw = item.get("features") or []
        feature_texts = [
            str(f.get("text") or "").strip()
            for f in features_raw
            if isinstance(f, dict) and str(f.get("text") or "").strip()
        ]

        # Extract coupon/promo hints
        promos: list[str] = []
        for sp in (price_obj.get("salesPromotions") or []):
            if not isinstance(sp, dict):
                continue
            p_name = str(sp.get("representativeFeatureName") or sp.get("name") or "").strip()
            inc = (sp.get("incentive") or {}).get("value")
            status = sp.get("acquiredStatus")
            if p_name:
                if inc and status == "notAcquiredByUser":
                    promos.append(f"{p_name}(-₩{int(round(float(inc))):,} 쿠폰)")
                else:
                    promos.append(p_name)

        loc = item.get("location") or {}
        lat = loc.get("lat")
        lon = loc.get("lng")

        terminal = item.get("nearbyTerminal") or {}
        st_name = str(terminal.get("name") or "").strip() or None
        st_mode = str(terminal.get("transportation") or "").strip()
        st_time = terminal.get("time")
        walk_min: int | None = None
        walk_text: str | None = None
        if st_name and isinstance(st_time, (int, float)):
            walk_text = f"{st_name} {st_mode} {int(st_time)}분"
            if "도보" in st_mode or "walk" in st_mode.lower():
                walk_min = int(st_time)

        score_raw = item.get("reviewScore")
        rating_5: float | None = None
        if score_raw is not None:
            try:
                rv = float(score_raw)
                if 0 < rv <= 5.0:
                    rating_5 = rv
            except (TypeError, ValueError):
                pass
        reviews_cnt = item.get("totalReviews")
        try:
            reviews_int = int(reviews_cnt) if reviews_cnt is not None else None
        except (TypeError, ValueError):
            reviews_int = None

        path_id = str(item.get("pathId") or "").strip("/")
        area_name = None
        if "/cty_" in path_id:
            area_name = path_id.split("/cty_", 1)[1].split("/", 1)[0].replace("_", " ")

        url = (
            f"https://travel.rakuten.com/{locale_path}/hotel_info_item/{path_id}/"
            if path_id
            else build_rakuten_global_search_url(
                query.location.city,
                stay.checkin.strftime("%Y%m%d"),
                stay.checkout.strftime("%Y%m%d"),
                adults=query.room.adults,
            )
        )

        out.append(
            {
                "id": pid,
                "name": name,
                "total_krw": total_krw,
                "base_krw": int(round(float(price_obj["base"]))) if price_obj.get("base") else None,
                "discount_rate": price_obj.get("discountRate"),
                "taxes_included": bool(price_obj.get("isConsumptionTaxIncluded", True)),
                "features": feature_texts,
                "promos": promos[:3],
                "lat": float(lat) if lat is not None else None,
                "lon": float(lon) if lon is not None else None,
                "station_name": st_name,
                "walk_min": walk_min,
                "walk_text": walk_text,
                "rating_5": rating_5,
                "review_count": reviews_int,
                "area_name": area_name,
                "url": url,
                "has_member_only": bool(item.get("hasMemberOnly", False)),
                "from_cache": from_cache,
            }
        )
    return out


def extract_rakuten_global_from_dom_cards(
    cards: list[dict[str, str]],
    *,
    locale_path: str = "kor/ko-kr",
) -> list[dict[str, Any]]:
    """Pure fallback parser converting rendered card `{href, text}` snapshots into hotel dicts."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for card in cards:
        href = str(card.get("href") or "")
        text = re.sub(r"\s+", " ", str(card.get("text") or "")).strip()
        if not text:
            continue
        hm = _HOTEL_HREF_RE.search(href)
        if not hm:
            continue
        rel_path = hm.group(2)
        parts = [p for p in rel_path.strip("/").split("/") if p]
        pid = parts[-1] if parts else ""
        if not pid or pid in seen:
            continue
        seen.add(pid)

        price_matches = [int(m.replace(",", "")) for m in _KRW_PRICE_RE.findall(text)]
        if not price_matches:
            continue
        total_krw = min(price_matches)

        # Heuristic hotel name: text before first standard badge/label
        name = re.split(
            r"(?:예약 무료 취소|룸 온리|욕실 및 화장실|화장실은 있지만|객실 내 인터넷|캡슐룸|SUPER SALE|Rakuten Special|Hotel Discount)",
            text,
            maxsplit=1,
        )[0].strip()
        if not name or len(name) < 2:
            name = f"Rakuten Hotel #{pid}"

        features: list[str] = []
        for token in (
            "욕실 및 화장실 있음",
            "화장실은 있지만 욕실 없음",
            "캡슐룸",
            "도미토리",
            "공용 객실",
            "룸 온리 (식사 없음)",
            "금연",
            "흡연",
        ):
            if token in text:
                features.append(token)

        wm = _WALK_MIN_RE.search(text)
        st_name = wm.group(1) if wm else None
        walk_min = int(wm.group(2)) if wm else None
        walk_text = wm.group(0) if wm else None

        # Extract rating (1.0..5.0)
        rating_5: float | None = None
        rm = re.search(r"(?:분|건)\s+([1-4]\.\d|5\.0|[1-5])(?:\s+(?:매우 좋음|훌륭함|좋음|보통|최고|이용|₩|SUPER|Rakuten))", text)
        if rm:
            try:
                rating_5 = float(rm.group(1))
            except ValueError:
                rating_5 = None

        cm = _REVIEWS_COUNT_RE.search(text)
        review_count = int(cm.group(1).replace(",", "")) if cm else None

        area_name = None
        for seg in parts:
            if seg.startswith("cty_"):
                area_name = seg[4:].replace("_", " ")
                break

        out.append(
            {
                "id": pid,
                "name": name,
                "total_krw": total_krw,
                "base_krw": max(price_matches) if len(price_matches) > 1 else None,
                "taxes_included": True,
                "features": features,
                "promos": [],
                "lat": None,
                "lon": None,
                "station_name": st_name,
                "walk_min": walk_min,
                "walk_text": walk_text,
                "rating_5": rating_5,
                "review_count": review_count,
                "area_name": area_name,
                "url": f"https://travel.rakuten.com{rel_path}",
                "has_member_only": False,
                "from_cache": False,
            }
        )
    return out


class RakutenGlobalBrowserProvider(BaseProvider):
    """Local Chrome adapter for `travel.rakuten.com/kor/ko-kr/` (0 SerpApi calls)."""

    provider_id = PlatformId.RAKUTEN

    def __init__(
        self,
        settings: AppSettings,
        cache: SQLiteCache,
        profile_manager: BrowserProfileManager | None = None,
        allow_interactive_cli_prompt: bool = False,
    ) -> None:
        self.settings = settings
        self.cache = cache
        self.profile_manager = profile_manager or BrowserProfileManager(
            settings.browser_profile_dir
        )
        self.allow_interactive_cli_prompt = allow_interactive_cli_prompt

    def cache_key_for(
        self,
        city: str,
        checkin: date,
        checkout: date,
        adults: int = 1,
        max_pages: int = 3,
    ) -> str:
        return make_cache_key(
            "rakuten_global_browser_v1",
            {
                "city": city.strip().lower(),
                "checkin": checkin.isoformat(),
                "checkout": checkout.isoformat(),
                "adults": adults,
                "max_pages": max_pages,
            },
        )

    async def search_records(
        self,
        query: SearchQuery,
        stay: DateStay,
        *,
        max_pages: int = 3,
        force_refresh: bool = False,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Search global Rakuten Travel in Chrome and return `(raw_records, from_cache)`."""
        assert_personal_mode_allowed(query.mode)
        city_key = query.location.city.strip().lower()
        cache_key = self.cache_key_for(
            city_key, stay.checkin, stay.checkout, query.room.adults, max_pages
        )
        if not force_refresh:
            cached = self.cache.get(cache_key)
            if isinstance(cached, dict) and isinstance(cached.get("records"), list):
                recs = [dict(r, from_cache=True) for r in cached["records"]]
                return recs, True

        from playwright.async_api import async_playwright

        url = build_rakuten_global_search_url(
            city_key,
            stay.checkin.strftime("%Y%m%d"),
            stay.checkout.strftime("%Y%m%d"),
            adults=query.room.adults,
            rooms=1,
            sort_key="price_low_to_high",
        )

        # Reuse persistent Rakuten profile if initialized (member coupons), else clean ephemeral context
        use_profile = self.profile_manager.is_profile_initialized("rakuten")
        records_by_id: dict[str, dict[str, Any]] = {}

        async with async_playwright() as pw:
            browser = None
            if use_profile:
                profile_dir = self.profile_manager.ensure_secure_profile_dir("rakuten")
                context = await pw.chromium.launch_persistent_context(
                    user_data_dir=str(profile_dir),
                    channel="chrome",
                    headless=False,
                    viewport={"width": 1360, "height": 900},
                    locale="ko-KR",
                )
            else:
                browser = await pw.chromium.launch(channel="chrome", headless=False)
                context = await browser.new_context(
                    viewport={"width": 1360, "height": 900},
                    locale="ko-KR",
                )
            try:
                page = context.pages[0] if context.pages else await context.new_page()
                captured_payloads: list[dict[str, Any]] = []

                async def _on_resp(resp: Any) -> None:
                    try:
                        if (
                            "monterosa-api/v2/provider-summaries" in resp.url
                            and "faceting" not in resp.url
                            and resp.status == 200
                        ):
                            data = await resp.json()
                            if isinstance(data, dict):
                                captured_payloads.append(data)
                    except Exception:  # noqa: BLE001
                        pass

                page.on("response", _on_resp)
                await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                await page.wait_for_timeout(4500)

                await guard_page_against_challenge(
                    page,
                    provider="rakuten",
                    allow_interactive_cli_prompt=self.allow_interactive_cli_prompt,
                )

                # Always parse page 1 DOM cards (initial load is SSR and may skip XHR)
                async def _capture_dom_cards() -> list[dict[str, str]]:
                    return await page.evaluate(
                        """() => {
                            const out = [];
                            const seen = new Set();
                            for (const a of document.querySelectorAll("a[href*='hotel_info_item']")) {
                                const h = a.getAttribute("href") || "";
                                if (!h || seen.has(h)) continue;
                                seen.add(h);
                                const box = a.closest("article, li, section") || a.parentElement?.parentElement?.parentElement;
                                out.push({href: h, text: (box?.innerText || "").replace(/\\s+/g, " ")});
                            }
                            return out;
                        }"""
                    )

                for rec in extract_rakuten_global_from_dom_cards(await _capture_dom_cards()):
                    records_by_id[rec["id"]] = rec

                # Paginate gently (pages 2..max_pages) to capture structured JSON with exact lat/lng & coupons
                for page_num in range(2, max(1, max_pages) + 1):
                    try:
                        # Dismiss cookie overlay if blocking pagination buttons
                        ck_btn = page.locator("#onetrust-accept-btn-handler")
                        if await ck_btn.count():
                            await ck_btn.click(timeout=2000)
                            await page.wait_for_timeout(300)
                    except Exception:  # noqa: BLE001
                        pass

                    next_btn = page.locator("button[data-testid='pageButtons-item']").filter(
                        has_text=re.compile(rf"^\s*{page_num}\s*$")
                    )
                    if not await next_btn.count():
                        break
                    prev_count = len(captured_payloads)
                    try:
                        await next_btn.first.click(timeout=5000)
                        await page.wait_for_timeout(3500)
                        await guard_page_against_challenge(
                            page,
                            provider="rakuten",
                            allow_interactive_cli_prompt=self.allow_interactive_cli_prompt,
                        )
                    except ChallengeDetectedError:
                        raise
                    except Exception:  # noqa: BLE001
                        break

                    if len(captured_payloads) > prev_count:
                        for payload in captured_payloads[prev_count:]:
                            for rec in extract_rakuten_global_from_api_payload(
                                payload, query=query, stay=stay
                            ):
                                records_by_id[rec["id"]] = rec
                    else:
                        for rec in extract_rakuten_global_from_dom_cards(await _capture_dom_cards()):
                            records_by_id.setdefault(rec["id"], rec)

                # Also overlay any JSON captured during page 1
                for payload in captured_payloads:
                    for rec in extract_rakuten_global_from_api_payload(
                        payload, query=query, stay=stay
                    ):
                        records_by_id[rec["id"]] = rec
            finally:
                await context.close()
                if browser is not None:
                    await browser.close()

        all_records = sorted(
            records_by_id.values(), key=lambda r: r.get("total_krw") or 10**12
        )
        if all_records:
            self.cache.set(
                cache_key,
                "rakuten_global_browser_v1",
                {"records": all_records},
                ttl_seconds=self.settings.cache_ttl_seconds,
            )
        return all_records, False

    async def search(
        self,
        query: SearchQuery,
        stay: DateStay,
        *,
        max_pages: int = 3,
        force_refresh: bool = False,
    ) -> list[PlatformOffer]:
        if query.mode != ExecutionMode.LOCAL_PERSONAL:
            return []
        records, _ = await self.search_records(
            query, stay, max_pages=max_pages, force_refresh=force_refresh
        )
        offers: list[PlatformOffer] = []
        for rec in records:
            offers.extend(self.normalize(rec, query, stay))
        return offers

    def normalize(
        self,
        raw_item: dict[str, Any],
        query: SearchQuery,
        stay: DateStay,
    ) -> list[PlatformOffer]:
        now = datetime.now(timezone.utc)
        pid = str(raw_item.get("id") or "").strip()
        name = str(raw_item.get("name") or "").strip()
        total_krw = int(raw_item.get("total_krw") or 0)
        if not pid or not name or total_krw <= 0:
            return []

        fx = query.jpy_to_krw_rate
        total_jpy = int(round(total_krw / fx)) if fx > 0 else 0
        if total_jpy <= 0:
            return []

        features = list(raw_item.get("features") or [])
        is_private_room, bath_status, evidence = _classify_rakuten_global_features(
            name, features, exclude_guesthouses=query.room.exclude_guesthouses
        )
        promos = list(raw_item.get("promos") or [])
        plan_desc = " / ".join(features[:4])
        if promos:
            plan_desc = f"{plan_desc} | 프로모션: {', '.join(promos)}".strip(" |")

        price = build_price_breakdown(
            total_price_jpy=total_jpy,
            nights=stay.nights,
            adults=query.room.adults,
            city=query.location.city,
            jpy_to_krw_rate=fx,
            taxes_and_fees_included=bool(raw_item.get("taxes_included", True)),
        )
        # Preserve exact Rakuten KRW total (avoid rounding drift from KRW -> JPY -> KRW)
        price = price.model_copy(
            update={
                "total_price_krw": total_krw,
                "per_night_krw": int(round(total_krw / max(1, stay.nights))),
            }
        )

        r5 = raw_item.get("rating_5")
        rating_10 = round(float(r5) * 2.0, 2) if r5 is not None else None
        lat = raw_item.get("lat")
        lon = raw_item.get("lon")
        has_exact_coords = lat is not None and lon is not None

        return [
            PlatformOffer(
                provider=PlatformId.RAKUTEN,
                external_id=f"rakg_{pid}",
                checkin=stay.checkin,
                checkout=stay.checkout,
                nights=stay.nights,
                raw_name=name,
                normalized_name_key=normalize_stay_name(name),
                room_type_text=" / ".join(features[:3]),
                plan_description=plan_desc,
                amenities=features,
                is_private_room=is_private_room,
                bathroom_status=bath_status,
                classification_evidence=evidence,
                area_name=raw_item.get("area_name"),
                lat=float(lat) if has_exact_coords else None,
                lon=float(lon) if has_exact_coords else None,
                location_precision=(
                    LocationPrecision.EXACT if has_exact_coords else LocationPrecision.APPROXIMATE
                ),
                station_walk_text=raw_item.get("walk_text"),
                parsed_station_name=raw_item.get("station_name"),
                parsed_station_walk_minutes=raw_item.get("walk_min"),
                rating=rating_10,
                review_count=raw_item.get("review_count"),
                price=price,
                login_context=(
                    LoginContext.PERSONAL_BROWSER_VERIFIED
                    if raw_item.get("has_member_only")
                    else LoginContext.PERSONAL_BROWSER_SEARCH
                ),
                deeplink_url=str(raw_item.get("url") or ""),
                fetched_at=now,
                from_cache=bool(raw_item.get("from_cache", False)),
            )
        ]

    async def healthcheck(self) -> dict[str, Any]:
        return {
            "provider": "rakuten_global_browser",
            "supported_cities": sorted(RAKUTEN_GLOBAL_CITY_PATHS),
            "profile_initialized": self.profile_manager.is_profile_initialized("rakuten"),
            "mode_required": ExecutionMode.LOCAL_PERSONAL.value,
        }
