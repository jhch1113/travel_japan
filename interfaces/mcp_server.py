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
from core.pricing.fx_rate import fetch_live_jpy_to_krw_rate
from core.providers.airbnb_browser import AirbnbBrowserProvider
from core.services.trip_service import TripPlannerService
from interfaces.web_api_stub import create_configured_service


mcp = _MCPServerClass(
    "japan-stayfinder",
    instructions=(
        "일본 여행 숙소·항공권 통합 최저가 검색·비교 MCP 서버입니다. "
        "독실·객실 내 전용 욕실·역 도보·편의점 조건을 검증하며 라쿠텐·부킹·아고다·호텔스·에어비앤비 숙소, "
        "에어비앤비 상세 검증(전용욕실/역 도보/호스트/후기), Google Flights 항공권, "
        "그리고 날짜 구간별 항공+숙소 합산 총액 비교를 지원합니다."
    ),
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
    max_results: int = 10,
) -> dict[str, Any]:
    """조건(독실, 전용 욕실, 도미토리·게스트하우스 제외, 평점/예산, 역 도보 10분, 편의점/마트 400m)을 만족하는 일본 숙소 실질 최저가를 검색·비교합니다."""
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

    return {
        "summary_markdown": render_markdown_report(
            report, max_stays=safe_limit, max_unknown_stays=5
        ),
        "recommended_count": len(report.recommended_stays),
        "review_unknown_count": len(report.review_unknown_bathroom_stays),
        "excluded_budget_or_rating_count": report.excluded_budget_or_rating_count,
        "exchange_rate_jpy_to_krw": report.query.jpy_to_krw_rate,
        "dry_run_estimate": (
            report.dry_run_estimate.model_dump() if report.dry_run_estimate else None
        ),
        "provider_statuses": [s.model_dump() for s in report.provider_statuses],
        "top_stays": [
            s.model_dump(mode="json") for s in report.recommended_stays[:safe_limit]
        ],
        "review_unknown_stays": [
            s.model_dump(mode="json") for s in report.review_unknown_bathroom_stays[:5]
        ],
    }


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
    """일본 공휴일 달력(성인의 날 연휴, 연말연시 등)과 라쿠텐 시세를 결합해 날짜 범위 내 가장 저렴한 숙박 구간을 추천합니다."""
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
        "windows": [w.model_dump(mode="json") for w in windows],
        "recommended_windows": [
            w.model_dump(mode="json") for w in windows if w.selected_for_deep_search
        ],
    }


@mcp.tool()
async def get_filtered_deeplinks(
    city: str = "tokyo",
    checkin: str = "2027-01-04",
    nights: int = 4,
    adults: int = 1,
) -> dict[str, Any]:
    """5개 플랫폼(라쿠텐, 부킹닷컴, 아고다, 호텔스닷컴, 에어비앤비 집전체+전용욕실)의 필터가 적용된 검색 딥링크를 생성합니다."""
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
        "deeplinks": [lnk.model_dump(mode="json") for lnk in links],
    }


@mcp.tool()
async def verify_top_candidates_logged_in(
    preset_path: str | None = "presets/tokyo_2027_jan.yaml",
    top_n: int = 5,
    mock: bool = False,
) -> dict[str, Any]:
    """[local_personal 전용] 1차 탐색 상위 N개 후보를 내 로그인 Chrome 세션으로 열어 회원 할인가(Genius/VIP 등)를 재확인합니다."""
    if top_n < 1 or top_n > 20:
        raise ValueError(f"top_n은 1~20 사이 정수여야 합니다 (입력값: {top_n}).")

    # First run Stage 1 public_api search (cached) to obtain top candidates, then run Stage 2 verification
    stage1_query = _build_query(
        preset_path=preset_path,
        mode=ExecutionMode.PUBLIC_API.value,
        verify_top_n=top_n,
        mock=mock,
    )
    service = create_configured_service(allow_interactive_cli_prompt=False)
    base_report = await service.search_stays(stage1_query)

    verify_query = stage1_query.model_copy(
        update={"mode": ExecutionMode.LOCAL_PERSONAL, "verify_top_n": top_n}
    )
    verified_stays, statuses = await service.verify_top_candidates_logged_in(
        base_report.recommended_stays[:top_n],
        verify_query,
    )
    return {
        "verified_count": len(verified_stays),
        "statuses": [s.model_dump() for s in statuses],
        "verified_stays": [s.model_dump(mode="json") for s in verified_stays],
    }


@mcp.tool()
async def get_price_history(
    city: str | None = None,
    checkin: str | None = None,
    max_per_night_krw: int | None = None,
    only_drops: bool = False,
    limit: int = 20,
) -> dict[str, Any]:
    """SQLite에 누적 기록된 숙소 가격 히스토리와 직전 조회 대비 가격 하락 내역을 반환합니다."""
    settings = get_settings()
    store = PriceHistoryStore(settings.cache_db_path)
    items = store.query_latest_summary(
        city=city,
        checkin=checkin,
        max_per_night_krw=max_per_night_krw,
        only_drops=only_drops,
        limit=max(1, min(limit, 50)),
    )
    return {
        "count": len(items),
        "items": items,
    }


@mcp.tool()
async def inspect_airbnb_listings(
    room_ids: list[str],
    checkin: str = "2027-01-04",
    checkout: str = "2027-01-10",
    adults: int = 1,
    use_live_fx: bool = True,
    locale: str = "ko",
) -> dict[str, Any]:
    """[local_personal 전용] 에어비앤비 상위 후보(최대 5개) 상세 페이지를 로그인된 Chrome으로 열어 전용욕실 여부, 역 도보 설명, 호스트/슈퍼호스트, 평점·후기 요약, 총액을 정밀 추출합니다."""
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
        room_ids[:5],
        checkin=ci,
        checkout=co,
        adults=adults,
        jpy_to_krw_rate=fx_rate,
        mode=ExecutionMode.LOCAL_PERSONAL,
        locale=locale,
    )
    return batch.model_dump(mode="json")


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
    max_price_krw: int | None = None,
    use_live_fx: bool = True,
    dry_run: bool = True,
    force_refresh: bool = False,
    mock: bool = False,
) -> dict[str, Any]:
    """Google Flights(SerpApi)로 날짜 범위 내 N박 왕복 항공권 최저가와 4대 항공권 플랫폼(Google Flights·네이버항공·스카이스캐너·트립닷컴) 딥링크를 조회합니다. 기본값 dry_run=True로 예상 SerpApi 호출 수를 먼저 확인합니다."""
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
        max_price_krw=max_price_krw,
        use_live_fx=use_live_fx,
        dry_run=dry_run,
        force_refresh=force_refresh,
        mock=mock,
    )
    return report.model_dump(mode="json")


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
) -> dict[str, Any]:
    """날짜 범위 내 모든 N박 슬라이딩 구간의 [왕복 항공권 최저가 + 조건충족 숙소 N박 최저가 = 합산 총 여행경비]를 한 번에 비교·정렬합니다. 기본값 dry_run=True로 예상 SerpApi 호출 수(항공+숙소)를 먼저 확인합니다."""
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
    return report.model_dump(mode="json")


def main() -> None:
    """Run StayFinder MCP server over stdio."""
    mcp.run()


if __name__ == "__main__":
    main()
