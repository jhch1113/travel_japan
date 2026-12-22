"""Naver Flights (`flight.naver.com`) local Chrome browser adapter (0 SerpApi calls).

Why this exists:
- Korea -> Japan fares on Google Flights often miss domestic Korean travel agency group fares
  and card-discount promos visible on Naver Flights.
- Opens the sanctioned round-trip search URL in Chrome (reusing `./.browser_profile/naver_flights`
  when present), passively inspects loaded JSON responses and rendered DOM fare cards, and
  immediately pauses if any CAPTCHA/verification gate is detected (never bypasses).
- Raw offers are cached in SQLite under `naver_flights_rt_v1` for 6 hours (`21600s`). Time-window
  (`outbound_times` / `return_times`) and `include_card_discounts` filters are applied AFTER cache
  lookup so re-filtering costs 0 browser opens.
"""

from __future__ import annotations

import re
from datetime import date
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
from core.config import AppSettings
from core.models.flight import UnifiedFlightFare
from core.models.query import ExecutionMode
from core.providers.serpapi_flights import (
    normalize_origin_code,
    resolve_arrival_meta,
)

NAVER_CACHE_TTL_SECONDS = 3600  # 1 hour (flights change rapidly)

_CARD_DISCOUNT_RE = re.compile(
    r"(카드\s*할인|삼성\s*카드|현대\s*카드|신한\s*카드|KB\s*국민|국민\s*카드|롯데\s*카드|우리\s*카드|하나\s*카드|NH\s*농협|농협\s*카드|BC\s*카드|네이버\s*페이|간편\s*결제\s*할인|제휴\s*카드)",
    re.IGNORECASE,
)
_BAGGAGE_RE = re.compile(
    r"(위탁\s*수하물\s*미포함|수하물\s*미포함|위탁\s*수하물\s*\d+\s*kg|무료\s*수하물\s*\d+\s*kg|기내\s*수하물만)",
    re.IGNORECASE,
)
_TIME_PAIR_RE = re.compile(r"(\d{1,2}:\d{2})")
_AIRPORT_RE = re.compile(r"\b(ICN|GMP|SEL|NRT|HND|TYO|KIX|OSA|FUK|CTS|SPK|OKA|NGO)\b")
_KRW_AMOUNT_RE = re.compile(r"(?:왕복\s*)?(?:₩|￦)?\s*([1-9]\d{0,2}(?:,\d{3})+|\d{5,7})\s*원?")
_STOPS_NONSTOP_RE = re.compile(r"(직항|non[\s-]?stop)", re.IGNORECASE)
_STOPS_NUM_RE = re.compile(r"경유\s*(\d+)\s*회")
_KNOWN_AIRLINES: tuple[str, ...] = (
    "대한항공",
    "아시아나항공",
    "아시아나",
    "제주항공",
    "진에어",
    "티웨이항공",
    "이스타항공",
    "에어부산",
    "에어서울",
    "에어프레미아",
    "에어로케이",
    "집에어",
    "ZIPAIR",
    "피치항공",
    "ANA",
    "전일본공수",
    "JAL",
    "일본항공",
    "Korean Air",
    "Asiana",
    "Jeju Air",
    "Jin Air",
    "T'way",
    "Eastar",
    "Air Busan",
    "Air Seoul",
    "Air Premia",
    "Peach",
)


def parse_time_window_hours(spec: str | None) -> tuple[int, int] | None:
    """Parse `'5,11'` -> `(5, 11)` hour bounds (inclusive). Returns None if empty/invalid."""
    if not spec or not spec.strip():
        return None
    parts = [p.strip() for p in spec.split(",") if p.strip()]
    if len(parts) != 2:
        return None
    try:
        start_h, end_h = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if start_h < 0 or end_h > 23 or start_h > end_h:
        return None
    return start_h, end_h


def time_in_window(hhmm: str | None, spec: str | None) -> bool:
    """Return True if `hhmm` (`HH:MM`) falls within `spec` (`start_h,end_h`), or if no spec."""
    bounds = parse_time_window_hours(spec)
    if bounds is None:
        return True
    if not hhmm:
        return True
    m = re.search(r"(\d{1,2}):\d{2}", hhmm)
    if not m:
        return True
    hour = int(m.group(1))
    return bounds[0] <= hour <= bounds[1]


def classify_naver_payment_condition(text: str) -> tuple[str, str | None]:
    """Classify whether a Naver Flights fare requires a specific card/payment discount."""
    if not text:
        return "unconditional", None
    m = _CARD_DISCOUNT_RE.search(text)
    if m:
        return "card_discount", m.group(1).strip()
    return "unconditional", None


def _extract_baggage_note(text: str) -> str | None:
    m = _BAGGAGE_RE.search(text or "")
    return m.group(1).strip() if m else None


def _extract_airlines(text: str) -> list[str]:
    found: list[str] = []
    for name in _KNOWN_AIRLINES:
        if name.lower() in text.lower() and name not in found:
            found.append(name)
    return found


def build_naver_flights_url(
    *,
    origin: str,
    city: str,
    outbound_date: date,
    return_date: date,
    adults: int = 1,
    nonstop_only: bool = True,
    arrival_id: str | None = None,
) -> str:
    """Build official Naver Flights round-trip search URL."""
    norm_origin = normalize_origin_code(origin)
    primary_origin = norm_origin.split(",")[0]
    arr_meta = resolve_arrival_meta(city, arrival_id)
    dest_code = arr_meta["city_code"]
    naver_origin = (
        "SEL"
        if "," in norm_origin and {"ICN", "GMP"}.issubset(set(norm_origin.split(",")))
        else primary_origin
    )
    ob_ymd = outbound_date.strftime("%Y%m%d")
    ret_ymd = return_date.strftime("%Y%m%d")
    return (
        f"https://flight.naver.com/flights/international/"
        f"{naver_origin}-{dest_code}-{ob_ymd}/{dest_code}-{naver_origin}-{ret_ymd}"
        f"?adult={adults}&fareType=Y"
        + ("&isDirect=true" if nonstop_only else "")
    )


def _format_leg_summary(
    dep_airport: str,
    dep_time: str,
    arr_airport: str,
    arr_time: str,
    airline: str,
    price_note: str | None = None,
) -> str:
    base = " ".join(
        p for p in [dep_airport, dep_time, "->", arr_airport, arr_time, airline] if p
    )
    return f"{base} ({price_note})" if price_note else base


def extract_naver_flights_from_api_payload(
    payload: dict[str, Any],
    *,
    outbound_date: date,
    return_date: date,
    booking_url: str,
    jpy_to_krw_rate: float = 8.31,
) -> list[dict[str, Any]]:
    """Pure parser for passively captured Naver Flights JSON/GraphQL fare payloads.

    Supports both flat fare lists (`fares`, `itineraries`, `results`) and nested
    `data.internationalList.results` style structures.
    """
    candidates: list[Any] = []
    if isinstance(payload.get("fares"), list):
        candidates = payload["fares"]
    elif isinstance(payload.get("itineraries"), list):
        candidates = payload["itineraries"]
    elif isinstance(payload.get("results"), list):
        candidates = payload["results"]
    elif isinstance(payload.get("data"), dict):
        data = payload["data"]
        for key in ("internationalList", "flights", "search"):
            node = data.get(key)
            if isinstance(node, dict) and isinstance(node.get("results"), list):
                candidates = node["results"]
                break
            if isinstance(node, list):
                candidates = node
                break

    if not candidates:
        return []

    records: list[dict[str, Any]] = []
    for item in candidates:
        if not isinstance(item, dict):
            continue
        raw_price = item.get("price") or item.get("totalFare") or item.get("adultFare")
        if raw_price is None and isinstance(item.get("fare"), dict):
            raw_price = item["fare"].get("totalFare") or item["fare"].get("adult")
        if raw_price is None:
            continue
        try:
            price_krw = int(round(float(str(raw_price).replace(",", ""))))
        except (TypeError, ValueError):
            continue
        if price_krw < 50000:
            continue

        airlines_raw = item.get("airlines") or item.get("airline") or []
        if isinstance(airlines_raw, str):
            airlines = [airlines_raw.strip()] if airlines_raw.strip() else []
        elif isinstance(airlines_raw, list):
            airlines = [str(a).strip() for a in airlines_raw if str(a).strip()]
        else:
            airlines = []

        out_obj = item.get("outbound") if isinstance(item.get("outbound"), dict) else {}
        ret_obj = item.get("return") or item.get("inbound")
        ret_obj = ret_obj if isinstance(ret_obj, dict) else {}

        out_dep_time = str(out_obj.get("depTime") or item.get("outDepTime") or "")
        out_arr_time = str(out_obj.get("arrTime") or item.get("outArrTime") or "")
        out_dep_ap = str(out_obj.get("depAirport") or "")
        out_arr_ap = str(out_obj.get("arrAirport") or "")
        ret_dep_time = str(ret_obj.get("depTime") or item.get("retDepTime") or "")
        ret_arr_time = str(ret_obj.get("arrTime") or item.get("retArrTime") or "")
        ret_dep_ap = str(ret_obj.get("depAirport") or "")
        ret_arr_ap = str(ret_obj.get("arrAirport") or "")

        pay_text = " ".join(
            str(x)
            for x in [
                item.get("paymentCondition", ""),
                item.get("cardName", ""),
                item.get("discountLabel", ""),
                item.get("fareTypeLabel", ""),
            ]
            if x
        )
        pay_cond, pay_note = classify_naver_payment_condition(pay_text)
        baggage = str(item.get("baggageNote") or "").strip() or None
        stops = int(item.get("stops") or 0)

        out_airline = airlines[0] if airlines else ""
        ret_airline = airlines[-1] if airlines else out_airline
        records.append(
            {
                "outbound_date": outbound_date.isoformat(),
                "return_date": return_date.isoformat(),
                "price_krw": price_krw,
                "price_jpy": int(round(price_krw / max(jpy_to_krw_rate, 0.1))),
                "airlines": airlines,
                "out_dep_time": out_dep_time,
                "ret_dep_time": ret_dep_time,
                "outbound_summary": _format_leg_summary(
                    out_dep_ap, out_dep_time, out_arr_ap, out_arr_time, out_airline
                ),
                "return_summary": _format_leg_summary(
                    ret_dep_ap, ret_dep_time, ret_arr_ap, ret_arr_time, ret_airline
                )
                if (ret_dep_time or ret_dep_ap)
                else None,
                "stops": stops,
                "payment_condition": pay_cond,
                "payment_note": pay_note,
                "baggage_note": baggage,
                "booking_url": booking_url,
            }
        )
    return records


def extract_naver_flights_from_dom_cards(
    card_texts: list[str],
    *,
    outbound_date: date,
    return_date: date,
    booking_url: str,
    jpy_to_krw_rate: float = 8.31,
) -> list[dict[str, Any]]:
    """Resilient pure parser converting Naver Flights DOM card text blocks to raw records."""
    records: list[dict[str, Any]] = []
    for raw_text in card_texts:
        text = re.sub(r"\s+", " ", (raw_text or "").strip())
        if not text:
            continue

        # Prefer explicit won-denominated price matches in plausible round-trip range
        price_candidates: list[int] = []
        for m in _KRW_AMOUNT_RE.finditer(text):
            val_str = m.group(1).replace(",", "")
            try:
                val = int(val_str)
            except ValueError:
                continue
            if 70_000 <= val <= 5_000_000:
                price_candidates.append(val)
        if not price_candidates:
            continue
        price_krw = min(price_candidates)

        times = _TIME_PAIR_RE.findall(text)
        airports = _AIRPORT_RE.findall(text)
        airlines = _extract_airlines(text)

        out_dep_time = times[0] if len(times) >= 1 else ""
        out_arr_time = times[1] if len(times) >= 2 else ""
        ret_dep_time = times[2] if len(times) >= 3 else ""
        ret_arr_time = times[3] if len(times) >= 4 else ""

        out_dep_ap = airports[0] if len(airports) >= 1 else ""
        out_arr_ap = airports[1] if len(airports) >= 2 else ""
        ret_dep_ap = airports[2] if len(airports) >= 3 else ""
        ret_arr_ap = airports[3] if len(airports) >= 4 else ""

        if _STOPS_NONSTOP_RE.search(text):
            stops = 0
        else:
            sm = _STOPS_NUM_RE.search(text)
            stops = int(sm.group(1)) if sm else 0

        pay_cond, pay_note = classify_naver_payment_condition(text)
        baggage = _extract_baggage_note(text)

        out_airline = airlines[0] if airlines else ""
        ret_airline = airlines[1] if len(airlines) >= 2 else out_airline

        records.append(
            {
                "outbound_date": outbound_date.isoformat(),
                "return_date": return_date.isoformat(),
                "price_krw": price_krw,
                "price_jpy": int(round(price_krw / max(jpy_to_krw_rate, 0.1))),
                "airlines": airlines,
                "out_dep_time": out_dep_time,
                "ret_dep_time": ret_dep_time,
                "outbound_summary": _format_leg_summary(
                    out_dep_ap, out_dep_time, out_arr_ap, out_arr_time, out_airline
                ),
                "return_summary": _format_leg_summary(
                    ret_dep_ap, ret_dep_time, ret_arr_ap, ret_arr_time, ret_airline
                )
                if (ret_dep_time or ret_dep_ap)
                else None,
                "stops": stops,
                "payment_condition": pay_cond,
                "payment_note": pay_note,
                "baggage_note": baggage,
                "booking_url": booking_url,
            }
        )
    return records


def _build_mock_naver_flights(
    *,
    outbound_date: date,
    return_date: date,
    booking_url: str,
    jpy_to_krw_rate: float = 8.31,
) -> list[dict[str, Any]]:
    """Deterministic mock Naver Flights fares (includes unconditional + card_discount)."""
    return [
        {
            "outbound_date": outbound_date.isoformat(),
            "return_date": return_date.isoformat(),
            "price_krw": 248_000,
            "price_jpy": int(round(248_000 / max(jpy_to_krw_rate, 0.1))),
            "airlines": ["진에어"],
            "out_dep_time": "08:15",
            "ret_dep_time": "16:20",
            "outbound_summary": "ICN 08:15 -> NRT 10:45 진에어",
            "return_summary": "NRT 16:20 -> ICN 19:00 진에어",
            "stops": 0,
            "payment_condition": "card_discount",
            "payment_note": "삼성카드",
            "baggage_note": "위탁수하물 15kg",
            "booking_url": booking_url,
        },
        {
            "outbound_date": outbound_date.isoformat(),
            "return_date": return_date.isoformat(),
            "price_krw": 269_000,
            "price_jpy": int(round(269_000 / max(jpy_to_krw_rate, 0.1))),
            "airlines": ["제주항공"],
            "out_dep_time": "09:10",
            "ret_dep_time": "15:30",
            "outbound_summary": "ICN 09:10 -> NRT 11:35 제주항공",
            "return_summary": "NRT 15:30 -> ICN 18:10 제주항공",
            "stops": 0,
            "payment_condition": "unconditional",
            "payment_note": None,
            "baggage_note": "위탁수하물 미포함",
            "booking_url": booking_url,
        },
        {
            "outbound_date": outbound_date.isoformat(),
            "return_date": return_date.isoformat(),
            "price_krw": 255_000,
            "price_jpy": int(round(255_000 / max(jpy_to_krw_rate, 0.1))),
            "airlines": ["티웨이항공"],
            "out_dep_time": "15:40",
            "ret_dep_time": "10:15",
            "outbound_summary": "ICN 15:40 -> NRT 18:10 티웨이항공",
            "return_summary": "NRT 10:15 -> ICN 12:55 티웨이항공",
            "stops": 0,
            "payment_condition": "unconditional",
            "payment_note": None,
            "baggage_note": "위탁수하물 15kg",
            "booking_url": booking_url,
        },
    ]


class NaverFlightsBrowserProvider:
    """Local Chrome browser adapter for Naver Flights (`flight.naver.com`, 0 SerpApi calls)."""

    def __init__(
        self,
        settings: AppSettings,
        cache: SQLiteCache,
        *,
        allow_interactive_cli_prompt: bool = False,
    ) -> None:
        self.settings = settings
        self.cache = cache
        self.allow_interactive_cli_prompt = allow_interactive_cli_prompt

    def cache_key_for(
        self,
        *,
        origin: str,
        destination: str,
        outbound_date: date,
        return_date: date,
        adults: int = 1,
        nonstop_only: bool = True,
    ) -> str:
        return make_cache_key(
            "naver_flights_rt_v1",
            {
                "origin": normalize_origin_code(origin),
                "destination": normalize_origin_code(destination),
                "outbound_date": outbound_date.isoformat(),
                "return_date": return_date.isoformat(),
                "adults": adults,
                "nonstop_only": nonstop_only,
            },
        )

    def _filter_and_convert(
        self,
        records: list[dict[str, Any]],
        *,
        outbound_date: date,
        return_date: date,
        outbound_times: str | None = None,
        return_times: str | None = None,
        include_card_discounts: bool = True,
        nonstop_only: bool = True,
        jpy_to_krw_rate: float = 8.31,
        from_cache: bool = False,
        max_offers: int = 5,
    ) -> list[UnifiedFlightFare]:
        nights = max(1, (return_date - outbound_date).days)
        fares: list[UnifiedFlightFare] = []
        for rec in records:
            stops = int(rec.get("stops") or 0)
            if nonstop_only and stops > 0:
                continue
            pay_cond = str(rec.get("payment_condition") or "unconditional")
            if not include_card_discounts and pay_cond == "card_discount":
                continue
            if not time_in_window(rec.get("out_dep_time"), outbound_times):
                continue
            if not time_in_window(rec.get("ret_dep_time"), return_times):
                continue
            price_krw = int(rec.get("price_krw") or 0)
            if price_krw <= 0:
                continue
            price_jpy = int(
                rec.get("price_jpy") or round(price_krw / max(jpy_to_krw_rate, 0.1))
            )
            fares.append(
                UnifiedFlightFare(
                    outbound_date=outbound_date,
                    return_date=return_date,
                    nights=nights,
                    ticketing_type="naver_roundtrip",
                    source_site="naver_flights",
                    payment_condition=pay_cond,
                    payment_note=rec.get("payment_note"),
                    baggage_note=rec.get("baggage_note"),
                    total_price_krw=price_krw,
                    total_price_jpy=price_jpy,
                    airlines=list(rec.get("airlines") or []),
                    outbound_summary=str(rec.get("outbound_summary") or ""),
                    return_summary=rec.get("return_summary"),
                    return_detail_level="exact",
                    stops=int(rec.get("stops") or 0),
                    booking_url=rec.get("booking_url"),
                    from_cache=from_cache,
                )
            )
        fares.sort(
            key=lambda f: (
                f.total_price_krw,
                0 if f.payment_condition == "unconditional" else 1,
                f.stops,
            )
        )
        return fares[: max(1, max_offers)]

    async def search_roundtrip_window(
        self,
        *,
        city: str = "tokyo",
        origin: str = "ICN,GMP",
        arrival_id: str | None = None,
        outbound_date: date,
        return_date: date,
        adults: int = 1,
        nonstop_only: bool = True,
        outbound_times: str | None = None,
        return_times: str | None = None,
        include_card_discounts: bool = True,
        jpy_to_krw_rate: float = 8.31,
        max_offers: int = 5,
        force_refresh: bool = False,
        mock: bool = False,
    ) -> tuple[list[UnifiedFlightFare], bool, str | None]:
        """Search Naver Flights round-trip fares for one date window.

        Returns `(fares, from_cache, note_or_error)`.
        """
        batch = await self.search_roundtrip_windows(
            windows=[(outbound_date, return_date)],
            city=city,
            origin=origin,
            arrival_id=arrival_id,
            adults=adults,
            nonstop_only=nonstop_only,
            outbound_times=outbound_times,
            return_times=return_times,
            include_card_discounts=include_card_discounts,
            jpy_to_krw_rate=jpy_to_krw_rate,
            max_offers=max_offers,
            force_refresh=force_refresh,
            mock=mock,
        )
        key = f"{outbound_date.isoformat()}~{return_date.isoformat()}"
        item = batch.get(key) or {"fares": [], "from_cache": False, "note": None}
        return item["fares"], item["from_cache"], item["note"]

    async def search_roundtrip_windows(
        self,
        *,
        windows: list[tuple[date, date]],
        city: str = "tokyo",
        origin: str = "ICN,GMP",
        arrival_id: str | None = None,
        adults: int = 1,
        nonstop_only: bool = True,
        outbound_times: str | None = None,
        return_times: str | None = None,
        include_card_discounts: bool = True,
        jpy_to_krw_rate: float = 8.31,
        max_offers: int = 5,
        force_refresh: bool = False,
        mock: bool = False,
    ) -> dict[str, dict[str, Any]]:
        """Search multiple Naver Flights round-trip windows using ONE Chrome session (0 SerpApi calls)."""
        if not windows:
            return {}

        norm_origin = normalize_origin_code(origin)
        arr_meta = resolve_arrival_meta(city, arrival_id)
        eff_dest = arr_meta["arrival_id"]
        ttl_sec = int(getattr(self.settings, "flight_cache_ttl_seconds", NAVER_CACHE_TTL_SECONDS))

        results: dict[str, dict[str, Any]] = {}
        pending: list[tuple[date, date, str, str, str]] = []

        for out_d, ret_d in windows:
            win_key = f"{out_d.isoformat()}~{ret_d.isoformat()}"
            url = build_naver_flights_url(
                origin=norm_origin,
                city=city,
                outbound_date=out_d,
                return_date=ret_d,
                adults=adults,
                nonstop_only=nonstop_only,
                arrival_id=eff_dest,
            )
            cache_key = self.cache_key_for(
                origin=norm_origin,
                destination=eff_dest,
                outbound_date=out_d,
                return_date=ret_d,
                adults=adults,
                nonstop_only=nonstop_only,
            )
            cached_records = None if force_refresh else self.cache.get(cache_key)
            if isinstance(cached_records, list):
                fares = self._filter_and_convert(
                    cached_records,
                    outbound_date=out_d,
                    return_date=ret_d,
                    outbound_times=outbound_times,
                    return_times=return_times,
                    include_card_discounts=include_card_discounts,
                    nonstop_only=nonstop_only,
                    jpy_to_krw_rate=jpy_to_krw_rate,
                    from_cache=True,
                    max_offers=max_offers,
                )
                results[win_key] = {"fares": fares, "from_cache": True, "note": None}
            elif mock:
                raw_records = _build_mock_naver_flights(
                    outbound_date=out_d,
                    return_date=ret_d,
                    booking_url=url,
                    jpy_to_krw_rate=jpy_to_krw_rate,
                )
                self.cache.set(
                    cache_key,
                    "naver_flights_rt_v1",
                    raw_records,
                    ttl_seconds=ttl_sec,
                )
                fares = self._filter_and_convert(
                    raw_records,
                    outbound_date=out_d,
                    return_date=ret_d,
                    outbound_times=outbound_times,
                    return_times=return_times,
                    include_card_discounts=include_card_discounts,
                    nonstop_only=nonstop_only,
                    jpy_to_krw_rate=jpy_to_krw_rate,
                    from_cache=False,
                    max_offers=max_offers,
                )
                results[win_key] = {"fares": fares, "from_cache": False, "note": None}
            else:
                pending.append((out_d, ret_d, win_key, url, cache_key))

        if not pending:
            return results

        assert_personal_mode_allowed(ExecutionMode(self.settings.stayfinder_mode))

        from playwright.async_api import async_playwright

        profile_mgr = BrowserProfileManager(self.settings.browser_profile_dir)
        profile_dir = profile_mgr.get_profile_dir("naver_flights")

        async with async_playwright() as pw:
            context = await pw.chromium.launch_persistent_context(
                user_data_dir=str(profile_dir),
                channel="chrome",
                headless=False,
                viewport={"width": 1360, "height": 900},
                locale="ko-KR",
            )
            try:
                page = context.pages[0] if context.pages else await context.new_page()
                captured_payloads: list[dict[str, Any]] = []

                async def _on_resp(resp: Any) -> None:
                    try:
                        if resp.status != 200:
                            return
                        ct = resp.headers.get("content-type", "")
                        if "json" not in ct.lower():
                            return
                        if any(
                            tok in resp.url.lower()
                            for tok in ("graphql", "international", "fare", "flight")
                        ):
                            data = await resp.json()
                            if isinstance(data, dict):
                                captured_payloads.append(data)
                    except Exception:  # noqa: BLE001
                        pass

                page.on("response", _on_resp)

                for out_d, ret_d, win_key, url, cache_key in pending:
                    captured_payloads.clear()
                    raw_records: list[dict[str, Any]] = []
                    await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                    await page.wait_for_timeout(6000)

                    await guard_page_against_challenge(
                        page,
                        provider="naver_flights",
                        allow_interactive_cli_prompt=self.allow_interactive_cli_prompt,
                    )

                    for payload in captured_payloads:
                        raw_records.extend(
                            extract_naver_flights_from_api_payload(
                                payload,
                                outbound_date=out_d,
                                return_date=ret_d,
                                booking_url=url,
                                jpy_to_krw_rate=jpy_to_krw_rate,
                            )
                        )

                    if not raw_records:
                        card_texts: list[str] = await page.evaluate(
                            """() => {
                                const selectors = [
                                    "[class*='concurrent_ConcurrentItemContainer']",
                                    "[class*='indivisual_IndivisualItem']",
                                    "[class*='flight_item']",
                                    "li[class*='item']"
                                ];
                                const out = [];
                                const seen = new Set();
                                for (const sel of selectors) {
                                    for (const el of document.querySelectorAll(sel)) {
                                        const txt = (el.innerText || "").replace(/\\s+/g, " ").trim();
                                        if (!txt || txt.length < 25 || txt.length > 500 || seen.has(txt)) continue;
                                        if (/(원|₩|￦)/.test(txt) && /\\d{1,2}:\\d{2}/.test(txt)) {
                                            seen.add(txt);
                                            out.push(txt);
                                        }
                                    }
                                    if (out.length >= 20) break;
                                }
                                return out;
                            }"""
                        )
                        raw_records.extend(
                            extract_naver_flights_from_dom_cards(
                                card_texts,
                                outbound_date=out_d,
                                return_date=ret_d,
                                booking_url=url,
                                jpy_to_krw_rate=jpy_to_krw_rate,
                            )
                        )

                    self.cache.set(
                        cache_key,
                        "naver_flights_rt_v1",
                        raw_records,
                        ttl_seconds=ttl_sec,
                    )
                    fares = self._filter_and_convert(
                        raw_records,
                        outbound_date=out_d,
                        return_date=ret_d,
                        outbound_times=outbound_times,
                        return_times=return_times,
                        include_card_discounts=include_card_discounts,
                        nonstop_only=nonstop_only,
                        jpy_to_krw_rate=jpy_to_krw_rate,
                        from_cache=False,
                        max_offers=max_offers,
                    )
                    note = (
                        None
                        if fares
                        else "네이버 항공권에서 조건에 맞는 운임을 추출하지 못했습니다(딥링크로 직접 확인 권장)."
                    )
                    results[win_key] = {"fares": fares, "from_cache": False, "note": note}
            except ChallengeDetectedError:
                raise
            finally:
                await context.close()

        return results
