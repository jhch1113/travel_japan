"""MCP Server exposing Japan StayFinder tools for conversational invocation in Antigravity."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Any

# Support both official mcp SDK v2 (`MCPServer`) and v1 (`FastMCP`) seamlessly
try:
    from mcp.server.mcpserver import MCPServer as _MCPServerClass
except ImportError:  # pragma: no cover
    from mcp.server.fastmcp import FastMCP as _MCPServerClass  # type: ignore[no-redef]

from core.cache.airbnb_cache import AirbnbMetadataStore
from core.cache.price_history import PriceHistoryStore
from core.cache.sqlite_cache import SQLiteCache
from core.config import get_settings
from core.models.query import (
    DateStay,
    DateWindowSpec,
    ExecutionMode,
    LocationFilter,
    RoomFilter,
    SearchQuery,
    load_preset_yaml,
)
from core.pipeline.exporter import render_markdown_report
from core.pricing.airport_transit import format_stay_airport_access
from core.pricing.fx_rate import fetch_live_jpy_to_krw_rate
from core.providers.airbnb_browser import AirbnbBrowserProvider
from core.providers.rakuten_global_browser import RakutenGlobalBrowserProvider
from core.services.flight_matrix_service import FlightMatrixService
from core.services.trip_service import TripPlannerService
from interfaces.web_api_stub import create_configured_service


mcp = _MCPServerClass(
    "japan-stayfinder",
    instructions=(
        "일본 숙소·항공권 통합 검색 MCP. 전용욕실·역 도보 조건 검증, "
        "에어비앤비 상세 검증, 편도 항공 매트릭스, 라쿠텐 글로벌 검색 지원."
    ),
)

_TOKYO_SUBURB_KEYWORDS: tuple[str, ...] = (
    "hachioji",
    "machida",
    "tachikawa",
    "ome",
    "fuchu",
    "chofu",
    "hino",
    "tama",
    "kokubunji",
    "kunitachi",
    "nishitokyo",
    "higashimurayama",
    "musashino",
    "mitaka",
    "akishima",
    "fussa",
    "hamura",
    "inagi",
    "kiyose",
    "kodaira",
    "koganei",
    "komae",
    "higashikurume",
    "higashiyamato",
    "musashimurayama",
    "okutama",
    "hinohara",
    "narita",
    "chiba",
    "saitama",
    "yokohama",
    "kawasaki",
    "하치오지",
    "마치다",
    "타치카와",
    "오메",
    "후추",
    "조후",
    "히노",
    "나리타",
    "사이타마",
    "요코하마",
    "가와사키",
)


def _resolve_preset_path(preset_path: str | None) -> str | None:
    """Resolve preset path relative to cwd first, then relative to the stayfinder project root."""
    if not preset_path:
        return None
    p = Path(preset_path)
    if p.exists():
        return str(p)
    candidate = Path(__file__).resolve().parents[1] / preset_path
    if candidate.exists():
        return str(candidate)
    return preset_path


def _build_query(
    *,
    preset_path: str | None = None,
    city: str | None = None,
    priority_hubs: list[str] | None = None,
    range_start: str | None = None,
    range_end: str | None = None,
    nights: int | None = None,
    smart_top_k_windows: int | None = None,
    adults: int | None = None,
    min_rating: float | None = None,
    max_per_night_krw: int | None = None,
    max_per_night_jpy: int | None = None,
    max_total_krw: int | None = None,
    max_total_jpy: int | None = None,
    exclude_guesthouses: bool | None = None,
    mode: str | None = None,
    use_live_fx: bool = False,
    detail_top_n: int = 0,
    verify_top_n: int | None = None,
    dry_run: bool = False,
    force_refresh: bool = False,
    mock: bool = False,
) -> SearchQuery:
    settings = get_settings()
    resolved_mode = ExecutionMode(mode or settings.stayfinder_mode)
    resolved_preset = _resolve_preset_path(preset_path)

    if resolved_preset:
        return load_preset_yaml(
            resolved_preset,
            mode=resolved_mode,
            jpy_to_krw_rate=settings.jpy_to_krw_rate,
            use_live_fx=use_live_fx,
            detail_top_n=detail_top_n,
            verify_top_n=verify_top_n,
            dry_run=dry_run,
            force_refresh=force_refresh,
            mock=mock,
            date_window_overrides={
                "range_start": range_start,
                "range_end": range_end,
                "nights": nights,
                "smart_top_k_windows": smart_top_k_windows,
            },
            location_overrides={
                "city": city,
                "priority_hubs": priority_hubs,
            },
            room_overrides={
                "adults": adults,
                "exclude_guesthouses": exclude_guesthouses,
                "min_rating": min_rating,
                "max_per_night_krw": max_per_night_krw,
                "max_per_night_jpy": max_per_night_jpy,
                "max_total_krw": max_total_krw,
                "max_total_jpy": max_total_jpy,
            },
        )

    if not range_start or not range_end:
        raise ValueError(
            "preset_path를 지정하지 않은 경우 range_start와 range_end(YYYY-MM-DD)를 입력해야 합니다."
        )

    loc_kwargs: dict[str, Any] = {"city": city or "tokyo"}
    if priority_hubs is not None:
        loc_kwargs["priority_hubs"] = priority_hubs

    return SearchQuery(
        date_window=DateWindowSpec(
            range_start=date.fromisoformat(range_start),
            range_end=date.fromisoformat(range_end),
            nights=nights or 4,
            smart_top_k_windows=smart_top_k_windows if smart_top_k_windows is not None else 3,
        ),
        location=LocationFilter(**loc_kwargs),
        room=RoomFilter(
            adults=adults or 1,
            exclude_guesthouses=True if exclude_guesthouses is None else exclude_guesthouses,
            min_rating=min_rating,
            max_per_night_krw=max_per_night_krw,
            max_per_night_jpy=max_per_night_jpy,
            max_total_krw=max_total_krw,
            max_total_jpy=max_total_jpy,
        ),
        mode=resolved_mode,
        jpy_to_krw_rate=settings.jpy_to_krw_rate,
        use_live_fx=use_live_fx,
        detail_top_n=detail_top_n,
        verify_top_n=verify_top_n if verify_top_n is not None else 5,
        dry_run=dry_run,
        force_refresh=force_refresh,
        mock=mock,
    )


def _strip_none(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if v is not None and v != [] and v != {}}


def _hhmm(time_str: str) -> str:
    """Safely extract HH:MM from `'YYYY-MM-DD HH:MM'`, ISO timestamps, or `'HH:MM'`."""
    s = (time_str or "").strip()
    if "T" in s:
        s = s.split("T", 1)[1]
    elif " " in s:
        s = s.split(" ", 1)[1]
    return s[:5]


def _compact_stay(
    stay: Any, *, city: str | None = None, fx_rate: float = 8.31
) -> dict[str, Any]:
    """Token-efficient projection of `MergedStay` preserving all decision-relevant facts."""
    platform_prices: dict[str, int] = {}
    login_contexts: set[str] = set()
    for off in stay.offers:
        prov = off.provider.value
        tot = off.price.total_price_jpy
        if prov not in platform_prices or tot < platform_prices[prov]:
            platform_prices[prov] = tot
        if off.login_context.value != "anonymous_public_api":
            login_contexts.add(off.login_context.value)

    nb = stay.nearby
    return _strip_none(
        {
            "name": stay.canonical_name,
            "name_ja": (
                stay.canonical_name_ja
                if stay.canonical_name_ja and stay.canonical_name_ja != stay.canonical_name
                else None
            ),
            "dates": f"{stay.checkin.isoformat()}~{stay.checkout.isoformat()}({stay.nights}N)",
            "area": stay.area_name,
            "rating": stay.rating,
            "bathroom": stay.bathroom_status.value,
            "best_provider": stay.best_provider.value,
            "total_jpy": stay.best_total_jpy,
            "total_krw": stay.best_total_krw,
            "per_night_krw": stay.best_per_night_krw,
            "price_change_jpy": stay.price_change_jpy,
            "platform_prices_jpy": platform_prices if len(platform_prices) > 1 else None,
            "station": nb.nearest_station_name,
            "station_walk_min": nb.estimated_station_walk_minutes,
            "conv_400m": nb.convenience_count_within_400m or None,
            "mart_400m": nb.supermarket_count_within_400m or None,
            "hub_match": True if nb.priority_hub_matched else None,
            "airport_access": format_stay_airport_access(
                city,
                area_name=stay.area_name,
                lat=getattr(stay, "lat", None),
                lng=getattr(stay, "lng", None),
                jpy_to_krw_rate=fx_rate,
            ),
            "location_precision": (
                stay.location_precision.value
                if stay.location_precision.value != "exact"
                else None
            ),
            "login_contexts": sorted(login_contexts) or None,
            "url": stay.best_deeplink_url,
        }
    )


def _compact_window_quote(w: Any) -> dict[str, Any]:
    return _strip_none(
        {
            "checkin": w.checkin.isoformat(),
            "checkout": w.checkout.isoformat(),
            "nights": w.nights,
            "holidays": w.holiday_names,
            "peak_nights": w.weekend_or_holiday_nights,
            "surge_score": w.calendar_surge_score,
            "rakuten_min_jpy": w.rakuten_sample_min_jpy,
            "selected": True if w.selected_for_deep_search else None,
        }
    )


def _compact_flight_report(report: Any, *, include_all_deeplinks: bool = False) -> dict[str, Any]:
    windows_out: list[dict[str, Any]] = []
    for idx, w in enumerate(report.windows):
        compact_offers = []
        for off in w.offers:
            route = " -> ".join(
                f"{lg.departure_airport_id}({_hhmm(lg.departure_time)})-{lg.arrival_airport_id}({_hhmm(lg.arrival_time)})"
                for lg in off.legs
            )
            compact_offers.append(
                _strip_none(
                    {
                        "price_krw": off.price_krw,
                        "price_jpy": off.price_jpy,
                        "airlines": off.airlines,
                        "stops": off.stops,
                        "duration_min": off.total_duration_min,
                        "best": True if off.is_best_flight else None,
                        "route": route or None,
                        "notes": off.extensions[:2] if off.extensions else None,
                    }
                )
            )
        w_dict = _strip_none(
            {
                "outbound_date": w.outbound_date.isoformat(),
                "return_date": w.return_date.isoformat(),
                "nights": w.nights,
                "status": w.status,
                "from_cache": True if w.from_cache else None,
                "error": w.error_message,
                "lowest_price_krw": w.lowest_price_krw,
                "lowest_price_jpy": w.lowest_price_jpy,
                "price_level": (
                    w.price_insights.price_level if w.price_insights else None
                ),
                "offers": compact_offers,
                "deeplinks": (
                    {dl.platform: dl.url for dl in w.deeplinks}
                    if (include_all_deeplinks or idx == 0)
                    else None
                ),
            }
        )
        windows_out.append(w_dict)

    return _strip_none(
        {
            "city": report.city,
            "origin": report.origin,
            "destination": report.destination,
            "adults": report.adults,
            "nonstop_only": report.nonstop_only,
            "fx_rate": report.jpy_to_krw_rate,
            "dry_run": report.dry_run,
            "serpapi_calls_planned": report.serpapi_calls_planned,
            "serpapi_cache_hits": report.serpapi_cache_hits,
            "serpapi_calls_made": report.serpapi_calls_made,
            "windows": windows_out,
            "notes": report.notes,
        }
    )


def _compact_trip_report(report: Any, *, include_all_deeplinks: bool = False) -> dict[str, Any]:
    windows_out: list[dict[str, Any]] = []
    for idx, w in enumerate(report.windows):
        include_links = include_all_deeplinks or idx == 0
        windows_out.append(
            _strip_none(
                {
                    "checkin": w.checkin.isoformat(),
                    "checkout": w.checkout.isoformat(),
                    "nights": w.nights,
                    "holidays": w.holiday_names,
                    "surge_score": w.calendar_surge_score,
                    "flight_price_krw": w.flight_price_krw,
                    "flight_airline": w.flight_airline,
                    "flight_stops": w.flight_stops,
                    "flight_duration_min": w.flight_duration_min,
                    "flight_price_level": w.flight_price_level,
                    "stay_name": w.stay_name,
                    "stay_platform": w.stay_platform,
                    "stay_bathroom": w.stay_bathroom_status,
                    "stay_rating": w.stay_rating,
                    "stay_total_krw": w.stay_total_krw,
                    "stay_per_night_krw": w.stay_per_night_krw,
                    "stay_count_confirmed": w.stay_count_confirmed or None,
                    "stay_count_unknown": w.stay_count_unknown or None,
                    "combined_total_krw": w.combined_total_krw,
                    "transit_krw": w.airport_transit_rt_krw,
                    "transit_min": w.airport_transit_min,
                    "true_total_krw": w.true_trip_total_krw,
                    "delta_from_cheapest_krw": w.delta_from_cheapest_krw,
                    "flight_deeplinks": (
                        {dl.platform: dl.url for dl in w.flight_deeplinks}
                        if include_links and w.flight_deeplinks
                        else None
                    ),
                    "stay_deeplinks": (
                        w.stay_deeplink_urls if include_links and w.stay_deeplink_urls else None
                    ),
                }
            )
        )

    return _strip_none(
        {
            "city": report.city,
            "origin": report.origin,
            "destination": report.destination,
            "nights": report.nights,
            "adults": report.adults,
            "nonstop_only": report.nonstop_only,
            "fx_rate": report.jpy_to_krw_rate,
            "dry_run": report.dry_run,
            "total_windows": report.total_windows,
            "flight_serpapi_calls_needed": report.flight_serpapi_calls_needed,
            "hotel_serpapi_calls_needed": report.hotel_serpapi_calls_needed,
            "total_serpapi_calls_needed": report.total_serpapi_calls_needed,
            "serpapi_calls_made": report.serpapi_calls_made,
            "best_window": report.best_window_label,
            "windows": windows_out,
            "notes": report.notes,
        }
    )


@mcp.tool()
async def search_stays(
    preset_path: str | None = "presets/tokyo_2027_jan.yaml",
    city: str | None = None,
    priority_hubs: list[str] | None = None,
    range_start: str | None = None,
    range_end: str | None = None,
    nights: int | None = None,
    smart_top_k_windows: int | None = None,
    adults: int | None = None,
    min_rating: float | None = None,
    max_per_night_krw: int | None = None,
    max_per_night_jpy: int | None = None,
    max_total_krw: int | None = None,
    max_total_jpy: int | None = None,
    exclude_guesthouses: bool | None = None,
    mode: str | None = None,
    use_live_fx: bool = False,
    detail_top_n: int = 0,
    dry_run: bool = False,
    force_refresh: bool = False,
    mock: bool = False,
    max_results: int = 6,
    include_unknown: bool = False,
    include_markdown: bool = False,
    verbose: bool = False,
) -> dict[str, Any]:
    """전용욕실·예산·평점·역 도보 조건으로 숙소 최저가 검색 (기본 슬림 JSON)."""
    query = _build_query(
        preset_path=preset_path,
        city=city,
        priority_hubs=priority_hubs,
        range_start=range_start,
        range_end=range_end,
        nights=nights,
        smart_top_k_windows=smart_top_k_windows,
        adults=adults,
        min_rating=min_rating,
        max_per_night_krw=max_per_night_krw,
        max_per_night_jpy=max_per_night_jpy,
        max_total_krw=max_total_krw,
        max_total_jpy=max_total_jpy,
        exclude_guesthouses=exclude_guesthouses,
        mode=mode,
        use_live_fx=use_live_fx,
        detail_top_n=detail_top_n,
        dry_run=dry_run,
        force_refresh=force_refresh,
        mock=mock,
    )
    service = create_configured_service(allow_interactive_cli_prompt=False)
    report = await service.search_stays(query)
    safe_limit = max(1, max_results)

    shown_rec = report.recommended_stays[:safe_limit]
    show_unknown = include_unknown or verbose or len(shown_rec) == 0
    unknown_cap = 5 if verbose else 3
    shown_unk = (
        report.review_unknown_bathroom_stays[:unknown_cap] if show_unknown else []
    )

    if include_markdown:
        summary_md = render_markdown_report(
            report, max_stays=safe_limit, max_unknown_stays=unknown_cap
        )
    else:
        summary_md = (
            f"{report.query.location.city.upper()} | "
            f"조건 충족 숙소 총 {len(report.recommended_stays)}건 중 상위 {len(shown_rec)}건 "
            f"(전용욕실 미확정 {len(report.review_unknown_bathroom_stays)}건, "
            f"환율 1 JPY={report.query.jpy_to_krw_rate} KRW)"
        )

    statuses_out = [
        _strip_none(s.model_dump())
        for s in report.provider_statuses
        if verbose or not (s.status == "skipped" and s.offers_count == 0)
    ]

    return _strip_none(
        {
            "summary_markdown": summary_md,
            "recommended_count": len(report.recommended_stays),
            "review_unknown_count": len(report.review_unknown_bathroom_stays),
            "excluded_budget_or_rating_count": report.excluded_budget_or_rating_count,
            "exchange_rate_jpy_to_krw": report.query.jpy_to_krw_rate,
            "dry_run_estimate": (
                report.dry_run_estimate.model_dump()
                if (report.dry_run_estimate and (dry_run or verbose))
                else None
            ),
            "provider_statuses": statuses_out,
            "top_stays": [
                s.model_dump(mode="json")
                if verbose
                else _compact_stay(
                    s,
                    city=report.query.location.city,
                    fx_rate=report.query.jpy_to_krw_rate,
                )
                for s in shown_rec
            ],
            "review_unknown_stays": [
                s.model_dump(mode="json")
                if verbose
                else _compact_stay(
                    s,
                    city=report.query.location.city,
                    fx_rate=report.query.jpy_to_krw_rate,
                )
                for s in shown_unk
            ]
            if show_unknown
            else None,
        }
    )


@mcp.tool()
async def recommend_cheapest_dates(
    preset_path: str | None = "presets/tokyo_2027_jan.yaml",
    city: str | None = None,
    range_start: str | None = None,
    range_end: str | None = None,
    nights: int | None = None,
    smart_top_k_windows: int | None = None,
    mock: bool = False,
) -> dict[str, Any]:
    """일본 공휴일 달력과 라쿠텐 시세 기반 최저가 숙박 구간 추천."""
    query = _build_query(
        preset_path=preset_path,
        city=city,
        range_start=range_start,
        range_end=range_end,
        nights=nights,
        smart_top_k_windows=smart_top_k_windows,
        mock=mock,
    )
    service = create_configured_service(allow_interactive_cli_prompt=False)
    windows = await service.recommend_cheapest_dates(query)
    return {
        "city": query.location.city,
        "nights": query.date_window.nights,
        "windows": [_compact_window_quote(w) for w in windows],
        "recommended_windows": [
            f"{w.checkin.isoformat()} ~ {w.checkout.isoformat()}"
            for w in windows
            if w.selected_for_deep_search
        ],
    }


@mcp.tool()
async def get_filtered_deeplinks(
    city: str = "tokyo",
    checkin: str = "2027-01-04",
    nights: int = 4,
    adults: int = 1,
) -> dict[str, Any]:
    """5개 숙소 플랫폼의 필터 적용 검색 딥링크 생성."""
    try:
        ci = date.fromisoformat(checkin)
    except ValueError as exc:
        raise ValueError(
            f"checkin 날짜 형식이 올바르지 않습니다('{checkin}'): YYYY-MM-DD 형식이어야 합니다."
        ) from exc
    if nights < 1 or nights > 30:
        raise ValueError(f"nights는 1~30 사이 정수여야 합니다 (입력값: {nights}).")
    if adults < 1 or adults > 10:
        raise ValueError(f"adults는 1~10 사이 정수여야 합니다 (입력값: {adults}).")

    co = ci + timedelta(days=nights)
    stay = DateStay(checkin=ci, checkout=co, nights=nights)
    query = SearchQuery(
        date_window=DateWindowSpec(range_start=ci, range_end=co, nights=nights),
        location=LocationFilter(city=city),
        room=RoomFilter(adults=adults),
    )
    service = create_configured_service(allow_interactive_cli_prompt=False)
    links = service.get_filtered_deeplinks(query, [stay])
    return {
        "checkin": ci.isoformat(),
        "checkout": co.isoformat(),
        "deeplinks": [
            {
                "provider": lnk.provider.value,
                "summary": lnk.applied_filters_summary,
                "url": lnk.url,
            }
            for lnk in links
        ],
    }


@mcp.tool()
async def verify_top_candidates_logged_in(
    preset_path: str | None = "presets/tokyo_2027_jan.yaml",
    city: str | None = None,
    range_start: str | None = None,
    range_end: str | None = None,
    nights: int | None = None,
    adults: int | None = None,
    max_per_night_krw: int | None = None,
    top_n: int = 5,
    dry_run: bool = False,
    mock: bool = False,
    verbose: bool = False,
) -> dict[str, Any]:
    """[local_personal 전용] 상위 N개 후보 로그인 회원가 재확인 (dry_run 지원)."""
    if top_n < 1 or top_n > 20:
        raise ValueError(f"top_n은 1~20 사이 정수여야 합니다 (입력값: {top_n}).")

    # First run Stage 1 public_api search (cached) to obtain top candidates, then run Stage 2 verification
    stage1_query = _build_query(
        preset_path=preset_path,
        city=city,
        range_start=range_start,
        range_end=range_end,
        nights=nights,
        adults=adults,
        max_per_night_krw=max_per_night_krw,
        mode=ExecutionMode.PUBLIC_API.value,
        verify_top_n=top_n,
        dry_run=dry_run,
        mock=mock,
    )
    service = create_configured_service(allow_interactive_cli_prompt=False)
    base_report = await service.search_stays(stage1_query)

    if dry_run:
        return _strip_none(
            {
                "dry_run": True,
                "stage1_dry_run_estimate": (
                    base_report.dry_run_estimate.model_dump()
                    if base_report.dry_run_estimate
                    else None
                ),
                "note": "dry_run=True이므로 Stage-1 API 호출 및 Chrome 로그인 검증을 실행하지 않았습니다.",
            }
        )

    verify_query = stage1_query.model_copy(
        update={"mode": ExecutionMode.LOCAL_PERSONAL, "verify_top_n": top_n}
    )
    verified_stays, statuses = await service.verify_top_candidates_logged_in(
        base_report.recommended_stays[:top_n],
        verify_query,
    )
    return {
        "verified_count": len(verified_stays),
        "statuses": [_strip_none(s.model_dump()) for s in statuses],
        "verified_stays": [
            s.model_dump(mode="json") if verbose else _compact_stay(s)
            for s in verified_stays
        ],
    }


@mcp.tool()
async def get_price_history(
    city: str | None = None,
    checkin: str | None = None,
    max_per_night_krw: int | None = None,
    only_drops: bool = False,
    limit: int = 10,
    verbose: bool = False,
) -> dict[str, Any]:
    """SQLite 누적 숙소 가격 히스토리·하락 내역 조회 (기본 슬림 JSON)."""
    settings = get_settings()
    store = PriceHistoryStore(settings.cache_db_path)
    items = store.query_latest_summary(
        city=city,
        checkin=checkin,
        max_per_night_krw=max_per_night_krw,
        only_drops=only_drops,
        limit=max(1, min(limit, 50)),
    )
    if verbose:
        return {"count": len(items), "items": items}
    slim_items = [
        _strip_none(
            {
                "name": it.get("canonical_name"),
                "city": it.get("city"),
                "dates": f"{it.get('checkin')}~{it.get('checkout')}",
                "nights": it.get("nights"),
                "provider": it.get("best_provider"),
                "total_jpy": it.get("best_total_jpy"),
                "per_night_krw": it.get("best_per_night_krw"),
                "change_jpy": it.get("price_change_jpy")
                if it.get("price_change_jpy")
                else None,
                "min_jpy": it.get("min_seen_jpy"),
            }
        )
        for it in items
    ]
    return {"count": len(slim_items), "items": slim_items}


@mcp.tool()
async def inspect_airbnb_listings(
    room_ids: list[str],
    checkin: str = "2027-01-04",
    checkout: str = "2027-01-10",
    adults: int = 1,
    use_live_fx: bool = True,
    locale: str = "ko",
    use_cache: bool = True,
    force_refresh: bool = False,
    verbose: bool = False,
) -> dict[str, Any]:
    """[local_personal 전용] 에어비앤비 상세(최대 5개) 전용욕실·역·후기 검증 (14일/6시간 캐시)."""
    if not room_ids:
        raise ValueError("room_ids는 최소 1개 이상 지정해야 합니다.")
    try:
        ci = date.fromisoformat(checkin)
        co = date.fromisoformat(checkout)
    except ValueError as exc:
        raise ValueError(
            f"날짜 형식이 올바르지 않습니다(checkin='{checkin}', checkout='{checkout}'): YYYY-MM-DD 형식이어야 합니다."
        ) from exc
    if co <= ci:
        raise ValueError("checkout은 checkin 이후 날짜여야 합니다.")
    if adults < 1 or adults > 10:
        raise ValueError(f"adults는 1~10 사이 정수여야 합니다 (입력값: {adults}).")

    settings = get_settings()
    cache = SQLiteCache(settings.cache_db_path)
    fx_rate = settings.jpy_to_krw_rate
    if use_live_fx:
        fx_rate, _ = await fetch_live_jpy_to_krw_rate(
            cache, fallback_rate=settings.jpy_to_krw_rate
        )

    provider = AirbnbBrowserProvider(settings, allow_interactive_cli_prompt=False)
    batch = await provider.inspect_listings(
        room_ids,
        checkin=ci,
        checkout=co,
        adults=adults,
        jpy_to_krw_rate=fx_rate,
        mode=ExecutionMode.LOCAL_PERSONAL,
        locale=locale,
        use_cache=use_cache,
        force_refresh=force_refresh,
    )
    listings_out = []
    for item in batch.listings:
        d = item.model_dump(
            mode="json",
            exclude=set() if verbose else {"inspected_at", "property_type_summary", "price_text"},
        )
        if not verbose:
            for key in ("bathroom_evidence", "station_walk_snippets", "review_highlights"):
                if isinstance(d.get(key), list):
                    d[key] = d[key][:2]
        listings_out.append(_strip_none(d))

    return _strip_none(
        {
            "checkin": batch.checkin.isoformat(),
            "checkout": batch.checkout.isoformat(),
            "nights": batch.nights,
            "fx_rate": batch.jpy_to_krw_rate,
            "inspected_count": batch.inspected_count,
            "cache_hits": batch.cache_hits or None,
            "price_changes": batch.price_changes or None,
            "paused_challenge": True if batch.paused_challenge else None,
            "notes": batch.notes,
            "listings": listings_out,
        }
    )


@mcp.tool()
async def query_cached_airbnb(
    checkin: str | None = None,
    checkout: str | None = None,
    nights: int | None = None,
    max_per_night_krw: int | None = None,
    max_total_krw: int | None = None,
    min_rating_5: float | None = None,
    area_contains: str | None = None,
    confirmed_private_only: bool = False,
    only_price_drops: bool = False,
    limit: int = 15,
    verbose: bool = False,
) -> dict[str, Any]:
    """[Chrome·API 0회] 로컬 캐시 에어비앤비 메타·가격 스냅샷 즉시 필터링."""
    settings = get_settings()
    store = AirbnbMetadataStore(settings.cache_db_path.parent / "airbnb")
    rows = store.query_cached_rooms(
        checkin=checkin,
        checkout=checkout,
        nights=nights,
        max_per_night_krw=max_per_night_krw,
        max_total_krw=max_total_krw,
        min_rating_5=min_rating_5,
        area_contains=area_contains,
        confirmed_private_only=confirmed_private_only,
        only_price_drops=only_price_drops,
        limit=max(1, min(limit, 50)),
    )
    stats = store.stats()
    if not verbose:
        stats = {
            "cached_rooms": stats["cached_rooms"],
            "cached_price_snapshots": stats["cached_price_snapshots"],
        }
    return {"chrome_launched": False, "count": len(rows), **stats, "rooms": rows}


@mcp.tool()
async def search_flights(
    city: str = "tokyo",
    origin: str = "ICN",
    arrival_id: str | None = None,
    range_start: str = "2027-01-04",
    range_end: str = "2027-01-10",
    nights: int = 6,
    adults: int = 1,
    nonstop_only: bool = True,
    max_stops: int | None = None,
    outbound_times: str | None = None,
    return_times: str | None = None,
    max_price_krw: int | None = None,
    use_live_fx: bool = True,
    dry_run: bool = True,
    force_refresh: bool = False,
    mock: bool = False,
    max_offers_per_window: int = 3,
    deep_search: bool = False,
    include_all_deeplinks: bool = False,
    verbose: bool = False,
) -> dict[str, Any]:
    """Google Flights 왕복 최저가·딥링크 조회 (기본 dry_run=True)."""
    try:
        rs = date.fromisoformat(range_start)
        re_d = date.fromisoformat(range_end)
    except ValueError as exc:
        raise ValueError(
            "range_start/range_end 날짜 형식이 올바르지 않습니다(YYYY-MM-DD)."
        ) from exc
    if nights < 1 or nights > 30:
        raise ValueError(f"nights는 1~30 사이 정수여야 합니다 (입력값: {nights}).")
    if adults < 1 or adults > 9:
        raise ValueError(f"adults는 1~9 사이 정수여야 합니다 (입력값: {adults}).")

    settings = get_settings()
    cache = SQLiteCache(settings.cache_db_path)
    planner = TripPlannerService(settings, cache)
    report = await planner.search_flights(
        city=city,
        origin=origin,
        arrival_id=arrival_id,
        range_start=rs,
        range_end=re_d,
        nights=nights,
        adults=adults,
        nonstop_only=nonstop_only,
        max_stops=max_stops,
        outbound_times=outbound_times,
        return_times=return_times,
        max_price_krw=max_price_krw,
        use_live_fx=use_live_fx,
        dry_run=dry_run,
        force_refresh=force_refresh,
        mock=mock,
        max_offers_per_window=max(1, min(max_offers_per_window, 8)),
        deep_search=deep_search,
    )
    if verbose:
        return report.model_dump(mode="json")
    return _compact_flight_report(report, include_all_deeplinks=include_all_deeplinks)


@mcp.tool()
async def compare_trip_windows(
    city: str = "tokyo",
    origin: str = "ICN",
    arrival_id: str | None = None,
    priority_hubs: list[str] | None = None,
    range_start: str = "2027-01-04",
    range_end: str = "2027-01-12",
    nights: int = 6,
    adults: int = 1,
    nonstop_only: bool = True,
    max_stops: int | None = None,
    outbound_times: str | None = None,
    return_times: str | None = None,
    max_flight_price_krw: int | None = None,
    min_rating: float | None = 7.0,
    max_stay_per_night_krw: int | None = None,
    max_stay_total_krw: int | None = None,
    exclude_guesthouses: bool = True,
    include_stays: bool = True,
    max_windows: int = 6,
    use_live_fx: bool = True,
    dry_run: bool = True,
    force_refresh: bool = False,
    mock: bool = False,
    include_all_deeplinks: bool = False,
    verbose: bool = False,
) -> dict[str, Any]:
    """날짜 구간별 항공+숙소 합산 총액 비교 (매트릭스 캐시 재사용, 기본 dry_run=True)."""
    try:
        rs = date.fromisoformat(range_start)
        re_d = date.fromisoformat(range_end)
    except ValueError as exc:
        raise ValueError(
            "range_start/range_end 날짜 형식이 올바르지 않습니다(YYYY-MM-DD)."
        ) from exc
    if nights < 1 or nights > 30:
        raise ValueError(f"nights는 1~30 사이 정수여야 합니다 (입력값: {nights}).")
    if adults < 1 or adults > 9:
        raise ValueError(f"adults는 1~9 사이 정수여야 합니다 (입력값: {adults}).")

    settings = get_settings()
    cache = SQLiteCache(settings.cache_db_path)
    stay_service = (
        create_configured_service(settings, allow_interactive_cli_prompt=False)
        if include_stays
        else None
    )
    planner = TripPlannerService(settings, cache, stay_service=stay_service)
    report = await planner.compare_trip_windows(
        city=city,
        origin=origin,
        arrival_id=arrival_id,
        priority_hubs=priority_hubs,
        range_start=rs,
        range_end=re_d,
        nights=nights,
        adults=adults,
        nonstop_only=nonstop_only,
        max_stops=max_stops,
        outbound_times=outbound_times,
        return_times=return_times,
        max_flight_price_krw=max_flight_price_krw,
        min_rating=min_rating,
        max_stay_per_night_krw=max_stay_per_night_krw,
        max_stay_total_krw=max_stay_total_krw,
        exclude_guesthouses=exclude_guesthouses,
        include_stays=include_stays,
        max_windows=max_windows,
        use_live_fx=use_live_fx,
        dry_run=dry_run,
        force_refresh=force_refresh,
        mock=mock,
    )
    if verbose:
        return report.model_dump(mode="json")
    return _compact_trip_report(report, include_all_deeplinks=include_all_deeplinks)


def _compact_matrix_pair(pair: Any) -> dict[str, Any]:
    o = pair.outbound
    r = pair.inbound
    out_fno = f" {o.flight_number}" if o.flight_number else ""
    ret_fno = f" {r.flight_number}" if r.flight_number else ""
    return _strip_none(
        {
            "dates": f"{pair.outbound_date.isoformat()}~{pair.return_date.isoformat()}",
            "nights": pair.nights,
            "total_krw": pair.total_price_krw,
            "total_jpy": pair.total_price_jpy,
            "delta_krw": pair.delta_from_cheapest_krw or None,
            "price_change_krw": pair.price_delta_krw if pair.price_delta_krw else None,
            "same_airline": pair.same_airline,
            "out": f"{o.dep_airport} {o.dep_time}->{o.arr_airport} {o.arr_time} {o.airline}{out_fno} (₩{o.price_krw:,})",
            "ret": f"{r.dep_airport} {r.dep_time}->{r.arr_airport} {r.arr_time} {r.airline}{ret_fno} (₩{r.price_krw:,})",
        }
    )


def _mini_unified_fare(fare: Any) -> dict[str, Any]:
    """Ultra-compact fare pointer for summary buckets to avoid 3–4× duplication."""
    return _strip_none(
        {
            "dates": f"{fare.outbound_date.isoformat()}~{fare.return_date.isoformat()}",
            "krw": fare.total_price_krw,
            "eff_krw": (
                fare.effective_total_krw
                if (fare.effective_total_krw is not None and fare.effective_total_krw != fare.total_price_krw)
                else None
            ),
            "type": fare.ticketing_type,
            "site": fare.source_site,
            "pay": fare.payment_condition,
            "pay_note": fare.payment_note,
            "airlines": fare.airlines or None,
        }
    )


def _compact_unified_fare(fare: Any) -> dict[str, Any]:
    return _strip_none(
        {
            "dates": f"{fare.outbound_date.isoformat()}~{fare.return_date.isoformat()}",
            "nights": fare.nights,
            "krw": fare.total_price_krw,
            "eff_krw": (
                fare.effective_total_krw
                if (fare.effective_total_krw is not None and fare.effective_total_krw != fare.total_price_krw)
                else None
            ),
            "transit_krw": fare.transit_rt_krw or None,
            "transit_min": fare.transit_min_oneway,
            "transit_route": fare.transit_route,
            "bag_krw": fare.baggage_addon_krw or None,
            "fx_fee_krw": fare.fx_fee_krw or None,
            "delta_krw": fare.delta_from_cheapest_krw or None,
            "type": fare.ticketing_type,
            "site": fare.source_site,
            "pay": fare.payment_condition,
            "pay_note": fare.payment_note,
            "baggage": fare.baggage_note,
            "risk": fare.risk_tag,
            "airlines": fare.airlines or None,
            "out": fare.outbound_summary or None,
            "ret": fare.return_summary,
            "ret_hint": fare.inferred_return_hint,
            "ret_detail": fare.return_detail_level if fare.return_detail_level != "exact" else None,
            "url": fare.booking_url,
        }
    )


def _compact_matrix_report(
    snap: Any,
    pairs: list[Any],
    *,
    unified: dict[str, Any] | None = None,
    verbose: bool = False,
) -> dict[str, Any]:
    if verbose:
        return {
            "snapshot": snap.model_dump(mode="json", exclude_none=True),
            "top_combinations": [p.model_dump(mode="json") for p in pairs],
        }
    include_days = bool(snap.dry_run)
    out_summary = (
        {
            d: _strip_none(
                {
                    "status": day.status,
                    "lowest_krw": day.lowest_price_krw,
                    "delta_krw": day.price_delta_krw if day.price_delta_krw else None,
                    "top": (
                        f"{day.offers[0].airline} {day.offers[0].dep_time}->{day.offers[0].arr_time}"
                        if day.offers
                        else None
                    ),
                }
            )
            for d, day in sorted(snap.outbound_days.items())
        }
        if include_days
        else None
    )
    ret_summary = (
        {
            d: _strip_none(
                {
                    "status": day.status,
                    "lowest_krw": day.lowest_price_krw,
                    "delta_krw": day.price_delta_krw if day.price_delta_krw else None,
                    "top": (
                        f"{day.offers[0].airline} {day.offers[0].dep_time}->{day.offers[0].arr_time}"
                        if day.offers
                        else None
                    ),
                }
            )
            for d, day in sorted(snap.return_days.items())
        }
        if include_days
        else None
    )
    return _strip_none(
        {
            "matrix_id": snap.matrix_id,
            "route": f"{snap.origin} -> {snap.destination}",
            "range": f"{snap.range_start.isoformat()} ~ {snap.range_end.isoformat()}",
            "min_nights": snap.min_nights,
            "max_nights": snap.max_nights,
            "outbound_times": snap.outbound_times,
            "return_times": snap.return_times,
            "dry_run": snap.dry_run,
            "serpapi": {
                "planned": snap.serpapi_calls_planned,
                "cache_hits": snap.serpapi_cache_hits,
                "made": snap.serpapi_calls_made,
            },
            "price_changes": snap.price_changes or None,
            "outbound_days": out_summary,
            "return_days": ret_summary,
            "top_combinations": (
                [_compact_matrix_pair(p) for p in pairs] if not unified else None
            ) or None,
            "unified_top": (
                [_compact_unified_fare(f) for f in unified["fares"]]
                if unified and unified.get("fares")
                else None
            ),
            "best_unconditional": (
                _mini_unified_fare(unified["best_unconditional"])
                if unified and unified.get("best_unconditional")
                else None
            ),
            "best_conditional": (
                _mini_unified_fare(unified["best_conditional"])
                if unified and unified.get("best_conditional")
                else None
            ),
            "by_type": (
                {k: _mini_unified_fare(v) for k, v in unified["by_ticketing_type"].items()}
                if unified and unified.get("by_ticketing_type")
                else None
            ),
            "coverage": unified.get("coverage") if unified else None,
            "freshness": unified.get("freshness") if unified else None,
            "notes": snap.notes or None,
        }
    )


@mcp.tool()
async def build_flight_matrix(
    city: str = "tokyo",
    origin: str = "ICN,GMP",
    arrival_id: str | None = None,
    range_start: str = "2027-01-03",
    range_end: str = "2027-01-11",
    min_nights: int = 5,
    max_nights: int | None = None,
    adults: int = 1,
    nonstop_only: bool = True,
    outbound_times: str | None = "5,11",
    return_times: str | None = "12,23",
    max_offers_per_day: int = 5,
    top_k: int = 8,
    deep_search: bool = False,
    verify_roundtrip_top_k: int = 0,
    verify_all_roundtrip: bool = False,
    include_naver: bool = False,
    target_area: str | None = None,
    transit_mode: str = "express",
    require_checked_baggage: bool = False,
    use_live_fx: bool = True,
    dry_run: bool = True,
    force_refresh: bool = False,
    mock: bool = False,
    verbose: bool = False,
) -> dict[str, Any]:
    """편도(O(M+N)) + 선택적 왕복(Google deep_search/네이버) 하이브리드 최저가 매트릭스 (기본 dry_run=True)."""
    try:
        rs = date.fromisoformat(range_start)
        re_d = date.fromisoformat(range_end)
    except ValueError as exc:
        raise ValueError(
            "range_start/range_end 날짜 형식이 올바르지 않습니다(YYYY-MM-DD)."
        ) from exc
    if adults < 1 or adults > 9:
        raise ValueError(f"adults는 1~9 사이 정수여야 합니다 (입력값: {adults}).")

    settings = get_settings()
    cache = SQLiteCache(settings.cache_db_path)
    svc = FlightMatrixService(settings, cache)
    snap = await svc.build_matrix(
        city=city,
        origin=origin,
        arrival_id=arrival_id,
        range_start=rs,
        range_end=re_d,
        min_nights=min_nights,
        max_nights=max_nights,
        adults=adults,
        nonstop_only=nonstop_only,
        outbound_times=outbound_times,
        return_times=return_times,
        max_offers_per_day=max(1, min(max_offers_per_day, 10)),
        use_live_fx=use_live_fx,
        dry_run=dry_run,
        force_refresh=force_refresh,
        mock=mock,
        deep_search=deep_search,
        verify_roundtrip_top_k=max(0, min(verify_roundtrip_top_k, 20)),
        verify_all_roundtrip=verify_all_roundtrip,
        include_naver=include_naver,
    )
    pairs = [] if dry_run else svc.query_combinations(snap, top_k=max(1, min(top_k, 20)))
    unified = (
        svc.query_unified_fares(
            snap,
            target_area=target_area,
            transit_mode=transit_mode,
            require_checked_baggage=require_checked_baggage,
            top_k=max(1, min(top_k, 20)),
        )
        if (not dry_run and (snap.roundtrip_fares or target_area or require_checked_baggage))
        else None
    )
    return _compact_matrix_report(snap, pairs, unified=unified, verbose=verbose)


@mcp.tool()
async def query_flight_matrix(
    matrix_id: str | None = None,
    min_nights: int | None = None,
    max_nights: int | None = None,
    max_total_krw: int | None = None,
    ticketing_types: list[str] | None = None,
    include_card_discounts: bool = True,
    same_airline_only: bool = False,
    include_airlines: list[str] | None = None,
    exclude_airlines: list[str] | None = None,
    exclude_outbound_dates: list[str] | None = None,
    exclude_return_dates: list[str] | None = None,
    target_area: str | None = None,
    transit_mode: str = "express",
    require_checked_baggage: bool = False,
    include_fx_fee: bool = False,
    top_k: int = 10,
) -> dict[str, Any]:
    """[API 0회] 저장된 항공 매트릭스 JSON(편도+왕복+네이버) 로컬 필터링·통합 정렬."""
    settings = get_settings()
    cache = SQLiteCache(settings.cache_db_path)
    svc = FlightMatrixService(settings, cache)

    if not matrix_id:
        saved = svc.list_matrices()
        if not saved:
            return {"count": 0, "matrices": [], "note": "저장된 항공권 매트릭스가 없습니다. 먼저 build_flight_matrix를 실행하세요."}
        matrix_id = str(saved[0]["matrix_id"])

    snap = svc.load_matrix(matrix_id)
    eff_k = max(1, min(top_k, 25))
    unified = svc.query_unified_fares(
        snap,
        min_nights=min_nights,
        max_nights=max_nights,
        max_total_krw=max_total_krw,
        ticketing_types=ticketing_types,
        include_card_discounts=include_card_discounts,
        same_airline_only=same_airline_only,
        include_airlines=include_airlines,
        exclude_airlines=exclude_airlines,
        exclude_outbound_dates=exclude_outbound_dates,
        exclude_return_dates=exclude_return_dates,
        target_area=target_area,
        transit_mode=transit_mode,
        require_checked_baggage=require_checked_baggage,
        include_fx_fee=include_fx_fee,
        top_k=eff_k,
    )
    return _strip_none(
        {
            "matrix_id": snap.matrix_id,
            "route": f"{snap.origin} -> {snap.destination}",
            "freshness": unified.get("freshness"),
            "serpapi_calls_made": 0,
            "count": len(unified["fares"]),
            "unified_fares": [_compact_unified_fare(f) for f in unified["fares"]],
            "best_unconditional": (
                _mini_unified_fare(unified["best_unconditional"])
                if unified.get("best_unconditional")
                else None
            ),
            "best_conditional": (
                _mini_unified_fare(unified["best_conditional"])
                if unified.get("best_conditional")
                else None
            ),
            "by_type": {
                k: _mini_unified_fare(v) for k, v in unified["by_ticketing_type"].items()
            },
            "coverage": unified.get("coverage"),
        }
    )


@mcp.tool()
async def search_naver_flights(
    city: str = "tokyo",
    origin: str = "ICN,GMP",
    arrival_id: str | None = None,
    outbound_date: str = "2027-01-03",
    return_date: str = "2027-01-09",
    windows: list[str] | None = None,
    adults: int = 1,
    nonstop_only: bool = True,
    outbound_times: str | None = None,
    return_times: str | None = None,
    include_card_discounts: bool = True,
    max_offers: int = 5,
    force_refresh: bool = False,
    mock: bool = False,
) -> dict[str, Any]:
    """[local_personal · SerpApi 0회] 네이버 항공권 왕복 최저가 조회(windows 배치 지원, 일반/카드할인 분리)."""
    from core.providers.naver_flights_browser import NaverFlightsBrowserProvider

    parsed_windows: list[tuple[date, date]] = []
    if windows:
        for w_str in windows[:8]:
            if "~" not in w_str:
                raise ValueError(f"windows 항목 형식은 YYYY-MM-DD~YYYY-MM-DD 입니다: {w_str}")
            a, b = w_str.split("~", 1)
            od, rd = date.fromisoformat(a.strip()), date.fromisoformat(b.strip())
            if rd <= od:
                raise ValueError(f"귀국일은 출발일 이후여야 합니다: {w_str}")
            parsed_windows.append((od, rd))
    else:
        try:
            out_d = date.fromisoformat(outbound_date)
            ret_d = date.fromisoformat(return_date)
        except ValueError as exc:
            raise ValueError("outbound_date/return_date 형식이 올바르지 않습니다(YYYY-MM-DD).") from exc
        if ret_d <= out_d:
            raise ValueError("return_date는 outbound_date 이후 날짜여야 합니다.")
        parsed_windows.append((out_d, ret_d))

    settings = get_settings()
    cache = SQLiteCache(settings.cache_db_path)
    fx_rate = settings.jpy_to_krw_rate
    if not mock:
        fx_rate, _ = await fetch_live_jpy_to_krw_rate(cache, fallback_rate=settings.jpy_to_krw_rate)

    prov = NaverFlightsBrowserProvider(settings, cache, allow_interactive_cli_prompt=False)
    batch = await prov.search_roundtrip_windows(
        windows=parsed_windows,
        city=city,
        origin=origin,
        arrival_id=arrival_id,
        adults=max(1, min(adults, 9)),
        nonstop_only=nonstop_only,
        outbound_times=outbound_times,
        return_times=return_times,
        include_card_discounts=include_card_discounts,
        jpy_to_krw_rate=fx_rate,
        max_offers=max(1, min(max_offers, 15)),
        force_refresh=force_refresh,
        mock=mock,
    )

    if len(parsed_windows) == 1:
        out_d, ret_d = parsed_windows[0]
        wk = f"{out_d.isoformat()}~{ret_d.isoformat()}"
        item = batch.get(wk) or {"fares": [], "from_cache": False, "note": None}
        fares = item["fares"]
        if fares:
            cheapest = fares[0].total_price_krw
            for f in fares:
                f.delta_from_cheapest_krw = f.total_price_krw - cheapest
        best_uncond = next((f for f in fares if f.payment_condition == "unconditional"), None)
        best_cond = next((f for f in fares if f.payment_condition == "card_discount"), None)
        return _strip_none(
            {
                "city": city.lower(),
                "dates": wk,
                "nights": (ret_d - out_d).days,
                "from_cache": True if item["from_cache"] else None,
                "serpapi_calls_made": 0,
                "count": len(fares),
                "best_unconditional": _mini_unified_fare(best_uncond) if best_uncond else None,
                "best_conditional": _mini_unified_fare(best_cond) if best_cond else None,
                "fares": [_compact_unified_fare(f) for f in fares],
                "note": item["note"],
            }
        )

    batch_out: list[dict[str, Any]] = []
    for wk, item in batch.items():
        fares = item["fares"]
        if fares:
            cheapest = fares[0].total_price_krw
            for f in fares:
                f.delta_from_cheapest_krw = f.total_price_krw - cheapest
        best_uncond = next((f for f in fares if f.payment_condition == "unconditional"), None)
        best_cond = next((f for f in fares if f.payment_condition == "card_discount"), None)
        batch_out.append(
            _strip_none(
                {
                    "dates": wk,
                    "from_cache": True if item["from_cache"] else None,
                    "count": len(fares),
                    "best_unconditional": _mini_unified_fare(best_uncond) if best_uncond else None,
                    "best_conditional": _mini_unified_fare(best_cond) if best_cond else None,
                    "fares": [_compact_unified_fare(f) for f in fares],
                    "note": item["note"],
                }
            )
        )
    return _strip_none(
        {
            "city": city.lower(),
            "serpapi_calls_made": 0,
            "window_count": len(batch_out),
            "windows": batch_out,
        }
    )


@mcp.tool()
async def search_rakuten_global(
    city: str = "tokyo",
    checkin: str = "2027-01-03",
    checkout: str = "2027-01-08",
    adults: int = 1,
    min_rating: float | None = 7.0,
    max_per_night_krw: int | None = None,
    area_include: list[str] | None = None,
    exclude_suburbs: bool = False,
    max_pages: int = 3,
    confirmed_private_only: bool = True,
    exclude_guesthouses: bool = True,
    use_live_fx: bool = True,
    force_refresh: bool = False,
    limit: int = 8,
    verbose: bool = False,
) -> dict[str, Any]:
    """[local_personal 전용 · SerpApi 0회] 글로벌 라쿠텐 트래블 숙소 검색 (6시간 캐시, 권역 필터 지원)."""
    try:
        ci = date.fromisoformat(checkin)
        co = date.fromisoformat(checkout)
    except ValueError as exc:
        raise ValueError("checkin/checkout 날짜 형식이 올바르지 않습니다(YYYY-MM-DD).") from exc
    if co <= ci:
        raise ValueError("checkout은 checkin 이후 날짜여야 합니다.")
    nights = (co - ci).days

    settings = get_settings()
    cache = SQLiteCache(settings.cache_db_path)
    fx_rate = settings.jpy_to_krw_rate
    if use_live_fx:
        fx_rate, _ = await fetch_live_jpy_to_krw_rate(cache, fallback_rate=fx_rate)

    q = SearchQuery(
        date_window=DateWindowSpec(range_start=ci, range_end=co, nights=nights),
        location=LocationFilter(city=city.lower()),
        room=RoomFilter(
            adults=adults,
            min_rating=min_rating,
            max_per_night_krw=max_per_night_krw,
            exclude_guesthouses=exclude_guesthouses,
        ),
        mode=ExecutionMode.LOCAL_PERSONAL,
        jpy_to_krw_rate=fx_rate,
    )
    stay = DateStay(checkin=ci, checkout=co, nights=nights)
    provider = RakutenGlobalBrowserProvider(
        settings, cache, allow_interactive_cli_prompt=False
    )
    offers = await provider.search(
        q, stay, max_pages=max(1, min(max_pages, 5)), force_refresh=force_refresh
    )

    area_tokens = [t.strip().lower() for t in (area_include or []) if t and t.strip()]
    city_low = city.lower()
    filtered = []
    for off in offers:
        if exclude_guesthouses and not off.is_private_room:
            continue
        if off.bathroom_status.value == "shared_excluded":
            continue
        if confirmed_private_only and off.bathroom_status.value != "confirmed_private":
            continue
        if min_rating is not None and (off.rating is None or off.rating < min_rating):
            continue
        if max_per_night_krw is not None and off.price.per_night_krw > max_per_night_krw:
            continue
        if exclude_suburbs or area_tokens:
            haystack = (
                f"{off.area_name or ''} {off.raw_name or ''} {off.parsed_station_name or ''}"
            ).lower()
            if exclude_suburbs and city_low == "tokyo":
                if any(kw in haystack for kw in _TOKYO_SUBURB_KEYWORDS):
                    continue
            if area_tokens and not any(tok in haystack for tok in area_tokens):
                continue
        filtered.append(off)

    filtered.sort(key=lambda o: o.price.total_price_krw)
    shown = filtered[: max(1, min(limit, 30))]
    all_cached = bool(shown) and all(o.from_cache for o in shown)
    any_cached = any(o.from_cache for o in shown)
    return _strip_none(
        {
            "city": city_low,
            "dates": f"{ci.isoformat()}~{co.isoformat()}",
            "nights": nights,
            "fx_rate": round(fx_rate, 4),
            "bath_filter": "confirmed_private" if confirmed_private_only else None,
            "from_cache": True if all_cached else (any_cached or None),
            "serpapi_calls_made": 0,
            "raw_count": len(offers),
            "filtered_count": len(filtered),
            "stays": [
                _strip_none(
                    {
                        "name": o.raw_name,
                        "area": o.area_name,
                        "total_krw": o.price.total_price_krw,
                        "per_night_krw": o.price.per_night_krw,
                        "total_jpy": o.price.total_price_jpy if verbose else None,
                        "rating_10": o.rating,
                        "reviews": o.review_count,
                        "bath": (
                            o.bathroom_status.value
                            if (verbose or not confirmed_private_only)
                            else None
                        ),
                        "station": o.parsed_station_name,
                        "walk_min": o.parsed_station_walk_minutes,
                        "airport_access": format_stay_airport_access(
                            city_low,
                            area_name=o.area_name,
                            lat=getattr(o, "lat", None),
                            lng=getattr(o, "lng", None),
                            jpy_to_krw_rate=fx_rate,
                        ),
                        "from_cache": (
                            True if (verbose and o.from_cache) else None
                        ),
                        "url": o.deeplink_url,
                    }
                )
                for o in shown
            ],
        }
    )


def main() -> None:
    """Run StayFinder MCP server over stdio."""
    mcp.run()


if __name__ == "__main__":
    main()
