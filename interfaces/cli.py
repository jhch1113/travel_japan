"""Typer + Rich CLI for Japan StayFinder."""

from __future__ import annotations

import asyncio
from datetime import date, timedelta
from pathlib import Path
from typing import Annotated, Optional

import typer
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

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
from core.models.result import SearchReport, WindowQuote
from core.pipeline.exporter import export_report
from core.pricing.fx_rate import fetch_live_jpy_to_krw_rate
from core.providers.airbnb_browser import AirbnbBrowserProvider
from core.services.flight_matrix_service import FlightMatrixService
from core.services.trip_service import TripPlannerService
from interfaces.web_api_stub import create_configured_service


app = typer.Typer(
    name="stayfinder",
    help="일본 여행 숙소 실질 최저가 검색·비교 도구 (라쿠텐·부킹·아고다·호텔스·에어비앤비)",
    no_args_is_help=True,
)
auth_app = typer.Typer(help="내 계정 로그인 브라우저 세션 준비 및 상태 확인 (Chrome 프로필)")
cache_app = typer.Typer(help="로컬 SQLite 캐시 통계 및 초기화")
app.add_typer(auth_app, name="auth")
app.add_typer(cache_app, name="cache")

console = Console()


def _resolve_query_from_cli(
    *,
    preset: Path | None,
    city: str | None,
    priority_hubs: list[str] | None = None,
    start_date: str | None,
    end_date: str | None,
    nights: int | None,
    top_k_windows: int | None,
    adults: int | None,
    max_station_walk: int | None,
    max_conv_dist: int | None,
    min_rating: float | None = None,
    max_per_night_jpy: int | None = None,
    max_per_night_krw: int | None = None,
    max_total_jpy: int | None = None,
    max_total_krw: int | None = None,
    exclude_guesthouses: bool | None = None,
    mode: ExecutionMode | None,
    jpy_rate: float | None,
    use_live_fx: bool = False,
    detail_top_n: int = 0,
    verify_top: int | None,
    include_unknown: bool,
    force_refresh: bool,
    dry_run: bool,
    mock: bool,
) -> SearchQuery:
    settings = get_settings()
    resolved_mode = mode or ExecutionMode(settings.stayfinder_mode)
    resolved_rate = jpy_rate or settings.jpy_to_krw_rate

    if preset is not None:
        return load_preset_yaml(
            preset,
            mode=resolved_mode,
            jpy_to_krw_rate=resolved_rate,
            use_live_fx=use_live_fx,
            detail_top_n=detail_top_n,
            verify_top_n=verify_top,
            force_refresh=force_refresh,
            dry_run=dry_run,
            mock=mock,
            date_window_overrides={
                "range_start": start_date,
                "range_end": end_date,
                "nights": nights,
                "smart_top_k_windows": top_k_windows,
            },
            location_overrides={
                "city": city,
                "priority_hubs": priority_hubs,
                "max_station_walk_minutes": max_station_walk,
                "max_convenience_or_mart_distance_m": max_conv_dist,
            },
            room_overrides={
                "adults": adults,
                "exclude_guesthouses": exclude_guesthouses,
                "include_unknown_bathroom_in_review": include_unknown,
                "min_rating": min_rating,
                "max_per_night_jpy": max_per_night_jpy,
                "max_per_night_krw": max_per_night_krw,
                "max_total_jpy": max_total_jpy,
                "max_total_krw": max_total_krw,
            },
        )

    if not start_date or not end_date:
        raise typer.BadParameter(
            "--preset을 지정하지 않은 경우 --start-date와 --end-date(YYYY-MM-DD)가 필요합니다."
        )

    loc_kwargs: dict[str, object] = {
        "city": city or "tokyo",
        "max_station_walk_minutes": max_station_walk or 10,
        "max_convenience_or_mart_distance_m": max_conv_dist or 400,
    }
    if priority_hubs is not None:
        loc_kwargs["priority_hubs"] = priority_hubs

    return SearchQuery(
        date_window=DateWindowSpec(
            range_start=date.fromisoformat(start_date),
            range_end=date.fromisoformat(end_date),
            nights=nights or 4,
            smart_top_k_windows=top_k_windows,
        ),
        location=LocationFilter(**loc_kwargs),  # type: ignore[arg-type]
        room=RoomFilter(
            adults=adults or 1,
            exclude_guesthouses=True if exclude_guesthouses is None else exclude_guesthouses,
            include_unknown_bathroom_in_review=include_unknown,
            min_rating=min_rating,
            max_per_night_jpy=max_per_night_jpy,
            max_per_night_krw=max_per_night_krw,
            max_total_jpy=max_total_jpy,
            max_total_krw=max_total_krw,
        ),
        mode=resolved_mode,
        jpy_to_krw_rate=resolved_rate,
        use_live_fx=use_live_fx,
        detail_top_n=detail_top_n,
        verify_top_n=verify_top if verify_top is not None else 5,
        force_refresh=force_refresh,
        dry_run=dry_run,
        mock=mock,
    )


def _print_windows_table(windows: list[WindowQuote]) -> None:
    table = Table(title="슬라이딩 날짜 구간별 시세·공휴일 비교", show_lines=False)
    table.add_column("선택", justify="center", style="bold yellow", no_wrap=True)
    table.add_column("체크인~아웃", style="cyan", min_width=13, no_wrap=True)
    table.add_column("공휴일 / 연휴", style="magenta")
    table.add_column("성수기", justify="right")
    table.add_column("라쿠텐(참고)", justify="right")
    table.add_column("병합 실질 최저가", justify="right", style="bold green")
    table.add_column("최저가 숙소 (플랫폼)")

    for w in windows:
        sel = "★" if w.selected_for_deep_search else ""
        hols = escape(", ".join(w.holiday_names)) if w.holiday_names else "-"
        rak = f"¥{w.rakuten_sample_min_jpy:,}" if w.rakuten_sample_min_jpy else "-"
        merged = (
            f"¥{w.best_merged_total_jpy:,}\n(₩{w.best_merged_total_krw:,})"
            if w.best_merged_total_jpy
            else "-"
        )
        best_stay = (
            f"{escape(w.best_stay_name)} {escape(f'[{w.best_provider.value}]')}"
            if w.best_stay_name and w.best_provider
            else "-"
        )
        table.add_row(
            sel,
            f"{w.checkin}\n~ {w.checkout}\n({w.nights}박)",
            hols,
            f"{w.calendar_surge_score:.2f}",
            rak,
            merged,
            best_stay,
        )
    console.print(table)


def _print_report(report: SearchReport, limit: int) -> None:
    q = report.query
    console.print(
        Panel.fit(
            f"[bold cyan]도시[/]: {q.location.city.upper()}  |  "
            f"[bold cyan]기간[/]: {q.date_window.range_start} ~ {q.date_window.range_end} ({q.date_window.nights}박)  |  "
            f"[bold cyan]모드[/]: {q.mode.value} {'[yellow](MOCK)[/]' if q.mock else ''}\n"
            f"[bold cyan]조건[/]: 성인 {q.room.adults}명 · 독실 · 전용욕실 · 역 도보 {q.location.max_station_walk_minutes}분 · "
            f"편의점/마트 {q.location.max_convenience_or_mart_distance_m}m 이내  |  "
            f"[bold cyan]환율[/]: 1 JPY = {q.jpy_to_krw_rate} KRW",
            title="Japan StayFinder 검색 요약",
        )
    )

    if q.dry_run and report.dry_run_estimate:
        est = report.dry_run_estimate
        est_table = Table(title="--dry-run 예상 API 쿼터 소모량 및 캐시 히트")
        est_table.add_column("항목")
        est_table.add_column("예상 수치", justify="right", style="bold")
        est_table.add_row("전체 슬라이딩 날짜 구간 수", f"{est.total_sliding_windows}개")
        est_table.add_row("스마트 선별 정밀 탐색 구간 수", f"{est.selected_windows_count}개")
        est_table.add_row(
            "라쿠텐 트래블 API 호출 (캐시 히트)",
            f"{est.rakuten_calls_needed}회 (캐시 {est.rakuten_cache_hits}회)",
        )
        est_table.add_row(
            "SerpApi Google Hotels 호출 (캐시 히트)",
            f"{est.serpapi_calls_needed}회 (캐시 {est.serpapi_cache_hits}회)",
        )
        if est.serpapi_detail_calls_planned > 0:
            est_table.add_row(
                "SerpApi 상세 OTA 분해 예정 (`--detail-top`)",
                f"최대 {est.serpapi_detail_calls_planned}회 (캐시 시 0회)",
            )
        est_table.add_row("OSM Overpass 공간 조회", est.overpass_note)
        est_table.add_row("로컬 브라우저 액션 예정 수", f"{est.browser_actions_planned}회")
        console.print(est_table)
        for warn in est.warnings:
            console.print(f"[yellow]• 안내:[/] {warn}")
        if report.windows:
            _print_windows_table(report.windows)
        return

    if report.windows:
        _print_windows_table(report.windows)

    stays = report.recommended_stays[: max(1, limit)]
    stay_table = Table(
        title=(
            f"조건 충족 실질 최저가 숙소 (confirmed_private: 총 {len(report.recommended_stays)}건 중 상위 {len(stays)}건 / "
            f"도미토리·게하·공용 제외 {report.excluded_shared_count}건, "
            f"예산·평점 제외 {report.excluded_budget_or_rating_count}건, "
            f"위치 제외 {report.excluded_location_count}건)"
        ),
        show_lines=True,
    )
    stay_table.add_column("#", justify="right", style="bold", no_wrap=True)
    stay_table.add_column("숙소명 / 좌표 정밀도", style="bold white", max_width=32)
    stay_table.add_column("체크인~아웃", style="cyan", min_width=12, no_wrap=True)
    stay_table.add_column("최저가 총액 / 1박", justify="right", style="bold green", no_wrap=True)
    stay_table.add_column("플랫폼별 가격 비교", max_width=30)
    stay_table.add_column("역 도보 / 400m 편의점·마트", max_width=30)
    stay_table.add_column("가격 기준 / 로그인 상태", max_width=28)

    for idx, s in enumerate(stays, start=1):
        best_off = s.offers[0]
        name_lines = [escape(s.canonical_name)]
        if s.canonical_name_ja and s.canonical_name_ja != s.canonical_name:
            name_lines.append(f"[dim]{escape(s.canonical_name_ja)}[/]")
        if s.rating is not None:
            name_lines.append(f"[yellow]★ {s.rating:.1f}/10[/]")
        if s.location_precision.value == "approximate":
            name_lines.append("[yellow]좌표: approximate(마스킹)[/]")

        delta_line = ""
        if s.price_change_jpy is not None and s.price_change_jpy < 0:
            delta_line = f"\n[bold cyan]▼¥{abs(s.price_change_jpy):,} 하락[/]"
        elif s.price_change_jpy is not None and s.price_change_jpy > 0:
            delta_line = f"\n[red]▲¥{s.price_change_jpy:,} 상승[/]"

        price_str = (
            f"¥{s.best_total_jpy:,}\n"
            f"₩{s.best_total_krw:,}\n"
            f"[dim](1박 ¥{s.best_per_night_jpy:,})[/]{delta_line}"
        )

        plat_lines = []
        for o in s.offers:
            disc = (
                f" [green](-¥{o.price.member_discount_jpy:,})[/]"
                if o.price.member_discount_jpy > 0
                else ""
            )
            marker = "★" if o.provider == s.best_provider else " "
            plat_lines.append(f"{marker}{o.provider.value}: ¥{o.price.total_price_jpy:,}{disc}")
        if s.max_platform_spread_jpy > 0:
            plat_lines.append(f"[cyan]최대 절약 ¥{s.max_platform_spread_jpy:,}[/]")

        nb = s.nearby
        loc_lines = [
            f"{escape(nb.nearest_station_name or '역')} 도보 {nb.estimated_station_walk_minutes or '?'}분 ({nb.nearest_station_distance_m or '?'}m)",
            f"편의점 {nb.convenience_count_within_400m} · 마트 {nb.supermarket_count_within_400m}"
            + (
                f" (최단 {nb.nearest_convenience_or_mart_distance_m}m)"
                if nb.nearest_convenience_or_mart_distance_m is not None
                else ""
            ),
        ]
        if nb.priority_hub_access_note:
            loc_lines.append(f"[magenta]{escape(nb.priority_hub_access_note)}[/]")

        login_badge = escape(f"[{best_off.login_context.value}]")
        basis_str = f"{escape(best_off.price.price_basis_label)}\n[cyan]{login_badge}[/]"

        stay_table.add_row(
            str(idx),
            "\n".join(name_lines),
            f"{s.checkin}\n~ {s.checkout}",
            price_str,
            "\n".join(plat_lines),
            "\n".join(loc_lines),
            basis_str,
        )

    console.print(stay_table)

    if report.review_unknown_bathroom_stays:
        unk_table = Table(
            title=f"별도 검토 목록 (bathroom_status=unknown: {len(report.review_unknown_bathroom_stays)}건 - 예약 전 전용욕실 확인 필요)"
        )
        unk_table.add_column("숙소명")
        unk_table.add_column("일정", style="cyan")
        unk_table.add_column("최저가", justify="right")
        unk_table.add_column("플랫폼")
        unk_table.add_column("객실 타입")
        for s in report.review_unknown_bathroom_stays[:10]:
            unk_table.add_row(
                escape(s.canonical_name),
                f"{s.checkin} ~ {s.checkout}",
                f"¥{s.best_total_jpy:,} (₩{s.best_total_krw:,})",
                s.best_provider.value,
                escape(s.offers[0].room_type_text),
            )
        console.print(unk_table)

    for st in report.provider_statuses:
        style = "green" if st.status in ("ok", "cached") else "yellow"
        msg = f" - {escape(st.message)}" if st.message else ""
        prov_label = escape(f"[{st.provider}]")
        console.print(
            f"[{style}]• {prov_label} status={st.status} (수집 오퍼 {st.offers_count}건){msg}[/]"
        )


@app.command("search")
def search_cmd(
    preset: Annotated[
        Optional[Path],
        typer.Option("--preset", "-p", help="YAML 프리셋 경로 (예: presets/tokyo_2027_jan.yaml)"),
    ] = None,
    city: Annotated[Optional[str], typer.Option("--city", help="도시 (tokyo, osaka, kyoto, fukuoka, sapporo 등)")] = None,
    priority_hub: Annotated[
        Optional[str],
        typer.Option("--priority-hub", help="우선 접근성 거점 (쉼표 구분, 예: shinjuku,shibuya)"),
    ] = None,
    start_date: Annotated[Optional[str], typer.Option("--start-date", help="탐색 시작일 YYYY-MM-DD")] = None,
    end_date: Annotated[Optional[str], typer.Option("--end-date", help="탐색 종료일 YYYY-MM-DD")] = None,
    nights: Annotated[Optional[int], typer.Option("--nights", "-n", help="숙박 박수")] = None,
    top_k_windows: Annotated[
        Optional[int], typer.Option("--top-k-windows", help="스마트 선별 상위 날짜 구간 수")
    ] = None,
    adults: Annotated[Optional[int], typer.Option("--adults", help="성인 인원")] = None,
    max_station_walk: Annotated[
        Optional[int], typer.Option("--max-station-walk", help="최대 역 도보 시간(분)")
    ] = None,
    max_conv_dist: Annotated[
        Optional[int], typer.Option("--max-conv-dist", help="편의점/마트 최대 반경(m)")
    ] = None,
    min_rating: Annotated[
        Optional[float], typer.Option("--min-rating", help="최소 이용객 평점 (10점 만점 기준, 예: 8.0)")
    ] = None,
    max_per_night_krw: Annotated[
        Optional[int], typer.Option("--max-per-night-krw", help="1박당 세금포함 최대 예산 (KRW, 예: 65000)")
    ] = None,
    max_per_night_jpy: Annotated[
        Optional[int], typer.Option("--max-per-night-jpy", help="1박당 세금포함 최대 예산 (JPY)")
    ] = None,
    max_total_krw: Annotated[
        Optional[int], typer.Option("--max-total-krw", help="총 숙박 최대 예산 (KRW)")
    ] = None,
    max_total_jpy: Annotated[
        Optional[int], typer.Option("--max-total-jpy", help="총 숙박 최대 예산 (JPY)")
    ] = None,
    exclude_guesthouses: Annotated[
        bool,
        typer.Option(
            "--exclude-guesthouses/--include-guesthouses",
            help="도미토리·게스트하우스 제외 여부 (기본: 제외, 그 외 호텔·비지호·맨션·아파트 등 모두 허용)",
        ),
    ] = True,
    mode: Annotated[
        Optional[ExecutionMode], typer.Option("--mode", help="public_api 또는 local_personal")
    ] = None,
    jpy_rate: Annotated[
        Optional[float], typer.Option("--jpy-rate", help="1 JPY당 원화 환율 (기본 8.31)")
    ] = None,
    live_fx: Annotated[
        bool, typer.Option("--live-fx/--no-live-fx", help="무료 환율 API(24시간 캐시) 자동 조회")
    ] = False,
    detail_top: Annotated[
        int, typer.Option("--detail-top", help="SerpApi property_token 상위 N개 숙소 OTA별 가격 분해")
    ] = 0,
    verify_top: Annotated[
        Optional[int], typer.Option("--verify-top", help="local_personal 모드 시 회원가 검증 후보 수")
    ] = None,
    include_unknown: Annotated[
        bool, typer.Option("--include-unknown/--no-include-unknown", help="전용욕실 미확정 후보 별도 표시")
    ] = True,
    force_refresh: Annotated[
        bool, typer.Option("--force-refresh", help="SQLite 캐시를 무시하고 새로 조회")
    ] = False,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="실제 API 호출 없이 예상 쿼터 소모량만 확인")
    ] = False,
    mock: Annotated[
        bool, typer.Option("--mock", help="API 키 없이 로컬 결정론적 Mock 데이터로 전 과정 검증")
    ] = False,
    limit: Annotated[int, typer.Option("--limit", help="화면에 표시할 최대 추천 숙소 수")] = 15,
    export: Annotated[
        Optional[Path], typer.Option("--export", "-o", help="결과 내보내기 파일 경로 (.md, .csv, .json)")
    ] = None,
) -> None:
    """조건을 만족하는 일본 숙소 실질 최저가를 검색·비교합니다."""
    parsed_hubs = (
        [h.strip().lower() for h in priority_hub.split(",") if h.strip()]
        if priority_hub
        else None
    )
    query = _resolve_query_from_cli(
        preset=preset,
        city=city,
        priority_hubs=parsed_hubs,
        start_date=start_date,
        end_date=end_date,
        nights=nights,
        top_k_windows=top_k_windows,
        adults=adults,
        max_station_walk=max_station_walk,
        max_conv_dist=max_conv_dist,
        min_rating=min_rating,
        max_per_night_jpy=max_per_night_jpy,
        max_per_night_krw=max_per_night_krw,
        max_total_jpy=max_total_jpy,
        max_total_krw=max_total_krw,
        exclude_guesthouses=exclude_guesthouses,
        mode=mode,
        jpy_rate=jpy_rate,
        use_live_fx=live_fx,
        detail_top_n=detail_top,
        verify_top=verify_top,
        include_unknown=include_unknown,
        force_refresh=force_refresh,
        dry_run=dry_run,
        mock=mock,
    )
    service = create_configured_service()
    report = asyncio.run(service.search_stays(query))
    _print_report(report, limit=limit)

    if export is not None:
        saved = export_report(report, export)
        console.print(f"\n[bold green]✓ 리포트 저장 완료:[/] {saved}")


@app.command("windows")
def windows_cmd(
    preset: Annotated[
        Optional[Path],
        typer.Option("--preset", "-p", help="YAML 프리셋 경로"),
    ] = None,
    city: Annotated[Optional[str], typer.Option("--city")] = None,
    start_date: Annotated[Optional[str], typer.Option("--start-date")] = None,
    end_date: Annotated[Optional[str], typer.Option("--end-date")] = None,
    nights: Annotated[Optional[int], typer.Option("--nights", "-n")] = None,
    top_k_windows: Annotated[Optional[int], typer.Option("--top-k-windows")] = None,
    mock: Annotated[bool, typer.Option("--mock")] = False,
) -> None:
    """날짜 범위 내 슬라이딩 윈도우별 일본 공휴일·라쿠텐 기준 최저가 구간을 비교합니다."""
    use_preset = preset
    if use_preset is None and not (start_date and end_date):
        default_preset = Path("presets/tokyo_2027_jan.yaml")
        if not default_preset.exists():
            default_preset = Path(__file__).resolve().parents[1] / "presets" / "tokyo_2027_jan.yaml"
        if default_preset.exists():
            use_preset = default_preset
    query = _resolve_query_from_cli(
        preset=use_preset,
        city=city,
        start_date=start_date,
        end_date=end_date,
        nights=nights,
        top_k_windows=top_k_windows,
        adults=None,
        max_station_walk=None,
        max_conv_dist=None,
        mode=ExecutionMode.PUBLIC_API,
        jpy_rate=None,
        verify_top=0,
        include_unknown=False,
        force_refresh=False,
        dry_run=False,
        mock=mock,
    )
    service = create_configured_service()
    quotes = asyncio.run(service.recommend_cheapest_dates(query))
    _print_windows_table(quotes)


@app.command("deeplinks")
def deeplinks_cmd(
    city: Annotated[str, typer.Option("--city", help="대상 도시")] = "tokyo",
    checkin: Annotated[str, typer.Option("--checkin", help="체크인 날짜 YYYY-MM-DD")] = "2027-01-04",
    nights: Annotated[int, typer.Option("--nights", "-n", help="숙박 박수")] = 4,
    adults: Annotated[int, typer.Option("--adults", help="성인 인원")] = 1,
) -> None:
    """유료 API 호출 없이 5대 플랫폼의 조건 필터가 반영된 검색 딥링크를 생성합니다."""
    ci = date.fromisoformat(checkin)
    co = ci + timedelta(days=nights)
    stay = DateStay(checkin=ci, checkout=co, nights=nights)
    query = SearchQuery(
        date_window=DateWindowSpec(range_start=ci, range_end=co, nights=nights),
        location=LocationFilter(city=city),
        room=RoomFilter(adults=adults),
    )
    service = create_configured_service()
    links = service.get_filtered_deeplinks(query, [stay])

    table = Table(title=f"5대 플랫폼 필터 검색 딥링크 ({city.upper()} / {ci} ~ {co})", show_lines=True)
    table.add_column("플랫폼", style="bold cyan", no_wrap=True)
    table.add_column("적용 필터", max_width=28)
    table.add_column("검색 URL", overflow="fold")
    for lnk in links:
        table.add_row(
            lnk.provider.value,
            escape(lnk.applied_filters_summary),
            escape(lnk.url),
        )
    console.print(table)


@auth_app.command("login")
def auth_login_cmd(
    provider: Annotated[
        str,
        typer.Option("--provider", "-p", help="로그인할 플랫폼 (airbnb, booking, agoda, hotels)"),
    ],
) -> None:
    """정식 macOS Chrome 채널로 플랫폼 전용 프로필을 띄워 수동 로그인(구글 SSO/패스키/2FA) 세션을 저장합니다."""
    from core.browser.profile_manager import BrowserProfileManager

    settings = get_settings()
    mgr = BrowserProfileManager(settings.browser_profile_dir)
    asyncio.run(mgr.interactive_login(provider))


@auth_app.command("status")
def auth_status_cmd() -> None:
    """플랫폼별 로컬 브라우저 프로필 준비 상태를 확인합니다 (쿠키·토큰 값은 절대 출력하지 않음)."""
    from core.browser.profile_manager import BrowserProfileManager

    settings = get_settings()
    mgr = BrowserProfileManager(settings.browser_profile_dir)
    statuses = mgr.list_profile_statuses()

    table = Table(title="로컬 브라우저 로그인 프로필 상태")
    table.add_column("플랫폼", style="bold cyan")
    table.add_column("프로필 초기화 여부")
    table.add_column("최근 로그인 준비 시각")
    table.add_column("프로필 디렉터리")
    for item in statuses:
        ready_str = "[green]준비됨[/]" if item["initialized"] else "[dim]미설정[/]"
        table.add_row(
            str(item["provider"]),
            ready_str,
            str(item["last_login_at"] or "-"),
            str(item["profile_dir"]),
        )
    console.print(table)


@auth_app.command("clear")
def auth_clear_cmd(
    provider: Annotated[
        str,
        typer.Option("--provider", "-p", help="삭제할 플랫폼 프로필 (airbnb, booking, agoda, hotels)"),
    ],
) -> None:
    """특정 플랫폼의 로컬 브라우저 세션 프로필을 삭제합니다."""
    from core.browser.profile_manager import BrowserProfileManager

    settings = get_settings()
    mgr = BrowserProfileManager(settings.browser_profile_dir)
    removed = mgr.clear_profile(provider)
    if removed:
        console.print(f"[green]✓ {provider} 브라우저 프로필을 삭제했습니다.[/]")
    else:
        console.print(f"[yellow]삭제할 {provider} 프로필이 없습니다.[/]")


@app.command("history")
def history_cmd(
    city: Annotated[Optional[str], typer.Option("--city", help="대상 도시 필터")] = None,
    checkin: Annotated[Optional[str], typer.Option("--checkin", help="체크인 날짜 필터 YYYY-MM-DD")] = None,
    max_per_night_krw: Annotated[
        Optional[int], typer.Option("--max-per-night-krw", help="1박당 원화 상한 필터")
    ] = None,
    only_drops: Annotated[
        bool, typer.Option("--only-drops", help="이전 기록 대비 가격이 하락한 숙소만 표시")
    ] = False,
    limit: Annotated[int, typer.Option("--limit", help="표시 건수")] = 20,
) -> None:
    """SQLite에 누적된 숙소 가격 히스토리 및 이전 조회 대비 가격 하락 내역을 조회합니다."""
    settings = get_settings()
    store = PriceHistoryStore(settings.cache_db_path)
    rows = store.query_latest_summary(
        city=city,
        checkin=checkin,
        max_per_night_krw=max_per_night_krw,
        only_drops=only_drops,
        limit=limit,
    )

    table = Table(title="숙소 가격 변동 히스토리 (SQLite)")
    table.add_column("도시", style="cyan", no_wrap=True)
    table.add_column("숙소명", style="bold white")
    table.add_column("일정", style="cyan", no_wrap=True)
    table.add_column("최신 총액 (1박)", justify="right", style="bold green", no_wrap=True)
    table.add_column("직전 대비", justify="right", no_wrap=True)
    table.add_column("역대 최저", justify="right", no_wrap=True)
    table.add_column("플랫폼", no_wrap=True)

    for r in rows:
        chg = r["price_change_jpy"]
        if chg is None:
            chg_str = "[dim]신규[/]"
        elif chg < 0:
            chg_str = f"[bold cyan]▼¥{abs(chg):,}[/]"
        elif chg > 0:
            chg_str = f"[red]▲¥{chg:,}[/]"
        else:
            chg_str = "[dim]변동없음[/]"
        table.add_row(
            str(r["city"]).upper(),
            escape(str(r["canonical_name"])),
            f"{r['checkin']}\n~ {r['checkout']}",
            f"¥{r['best_total_jpy']:,}\n(₩{r['best_per_night_krw']:,}/박)",
            chg_str,
            f"¥{r['min_seen_jpy']:,}",
            str(r["best_provider"]),
        )
    console.print(table)


@cache_app.command("stats")
def cache_stats_cmd() -> None:
    """SQLite 로컬 캐시 통계를 출력합니다."""
    settings = get_settings()
    cache = SQLiteCache(settings.cache_db_path)
    info = cache.stats()
    console.print(Panel.fit(f"DB 경로: {info['db_path']}\n유효 캐시 항목 수: {info['total_active']}건"))
    table = Table(title="네임스페이스별 캐시 현황")
    table.add_column("Namespace", style="cyan")
    table.add_column("Active", justify="right", style="green")
    table.add_column("Total", justify="right")
    for ns, counts in info["namespaces"].items():
        table.add_row(ns, str(counts["active"]), str(counts["total"]))
    console.print(table)


@cache_app.command("clear")
def cache_clear_cmd(
    namespace: Annotated[Optional[str], typer.Option("--namespace", help="특정 네임스페이스만 삭제")] = None,
) -> None:
    """SQLite 로컬 캐시를 비웁니다."""
    settings = get_settings()
    cache = SQLiteCache(settings.cache_db_path)
    deleted = cache.clear(namespace)
    console.print(f"[green]✓ 캐시 항목 {deleted}건을 삭제했습니다.[/]")


@app.command("airbnb-cache")
def airbnb_cache_cmd(
    checkin: Annotated[Optional[str], typer.Option("--checkin", help="체크인 YYYY-MM-DD")] = None,
    checkout: Annotated[Optional[str], typer.Option("--checkout", help="체크아웃 YYYY-MM-DD")] = None,
    nights: Annotated[Optional[int], typer.Option("--nights", "-n", help="박수")] = None,
    max_per_night_krw: Annotated[Optional[int], typer.Option("--max-per-night-krw", help="1박 상한 KRW")] = None,
    min_rating: Annotated[Optional[float], typer.Option("--min-rating-5", help="최소 평점(5점 만점)")] = None,
    area: Annotated[Optional[str], typer.Option("--area", help="지역/역 이름 포함 필터")] = None,
    confirmed_private: Annotated[bool, typer.Option("--confirmed-private", help="전용욕실 확정만")] = False,
    only_drops: Annotated[bool, typer.Option("--only-drops", help="직전 대비 가격 하락만")] = False,
    limit: Annotated[int, typer.Option("--limit", help="출력 건수")] = 20,
) -> None:
    """[Chrome·API 0회] 로컬 에어비앤비 메타데이터+가격 JSON 캐시를 조건별로 즉시 조회합니다."""
    from core.cache.airbnb_cache import AirbnbMetadataStore

    settings = get_settings()
    store = AirbnbMetadataStore(settings.cache_db_path.parent / "airbnb")
    rows = store.query_cached_rooms(
        checkin=checkin,
        checkout=checkout,
        nights=nights,
        max_per_night_krw=max_per_night_krw,
        min_rating_5=min_rating,
        area_contains=area,
        confirmed_private_only=confirmed_private,
        only_price_drops=only_drops,
        limit=limit,
    )
    info = store.stats()
    table = Table(
        title=f"에어비앤비 로컬 캐시 (방 {info['cached_rooms']}개 / 가격 {info['cached_price_snapshots']}건 | Chrome 0회)"
    )
    table.add_column("Room ID", style="cyan")
    table.add_column("제목 / 지역")
    table.add_column("역 도보")
    table.add_column("욕실")
    table.add_column("평점")
    table.add_column("일정 / 총액 (1박)", justify="right", style="green")
    for r in rows:
        price = (
            f"{r.get('dates', '-')}\n₩{r['total_krw']:,} (₩{r['per_night_krw']:,})"
            if r.get("total_krw") and r.get("per_night_krw")
            else "-"
        )
        if r.get("price_delta_krw"):
            price += f"\n{r['price_delta_krw']:+,}"
        table.add_row(
            str(r.get("room_id")),
            escape(f"{str(r.get('title', ''))[:30]}\n{r.get('area') or ''}"),
            escape(f"{r.get('station') or '-'} {r.get('walk_min') or ''}분" if r.get("walk_min") else (r.get("station") or "-")),
            str(r.get("bath") or "-"),
            f"★{r['rating_5']} ({r.get('reviews') or 0})" if r.get("rating_5") else "-",
            price,
        )
    console.print(table)


@app.command("inspect-airbnb")
def inspect_airbnb_cmd(
    room_ids: Annotated[str, typer.Argument(help="쉼표로 구분된 Airbnb room ID 또는 URL (최대 5개)")],
    checkin: Annotated[str, typer.Option("--checkin", help="체크인 날짜 YYYY-MM-DD")] = "2027-01-04",
    checkout: Annotated[str, typer.Option("--checkout", help="체크아웃 날짜 YYYY-MM-DD")] = "2027-01-10",
    adults: Annotated[int, typer.Option("--adults", help="성인 인원")] = 1,
    live_fx: Annotated[bool, typer.Option("--live-fx/--no-live-fx", help="실시간 환율 조회")] = True,
    force_refresh: Annotated[bool, typer.Option("--force-refresh", help="로컬 JSON 캐시 무시하고 Chrome으로 재점검")] = False,
) -> None:
    """[local_personal] 에어비앤비 상세 페이지를 Chrome으로 열어 전용욕실·역 도보·호스트·후기를 확인합니다 (캐시 유효 시 Chrome 생략)."""
    ids = [part.strip() for part in room_ids.split(",") if part.strip()]
    ci = date.fromisoformat(checkin)
    co = date.fromisoformat(checkout)
    settings = get_settings()
    cache = SQLiteCache(settings.cache_db_path)

    async def _run():
        rate = settings.jpy_to_krw_rate
        if live_fx:
            rate, _ = await fetch_live_jpy_to_krw_rate(cache, fallback_rate=rate)
        provider = AirbnbBrowserProvider(settings, allow_interactive_cli_prompt=True)
        return await provider.inspect_listings(
            ids,
            checkin=ci,
            checkout=co,
            adults=adults,
            jpy_to_krw_rate=rate,
            force_refresh=force_refresh,
        )

    batch = asyncio.run(_run())
    table = Table(title=f"에어비앤비 상세 검증 ({ci} ~ {co}, {batch.nights}박)")
    table.add_column("Room ID", style="cyan")
    table.add_column("제목 / 호스트", style="bold")
    table.add_column("전용욕실 판정")
    table.add_column("역 도보 / 지역")
    table.add_column("평점 / 총액", justify="right")

    for item in batch.listings:
        if item.status != "ok":
            table.add_row(item.room_id, f"[yellow]{item.status}[/]", escape(item.error_message or ""), "-", "-")
            continue
        host_str = item.host_name or "-"
        if item.is_superhost:
            host_str += " (슈퍼호스트)"
        st_str = (
            f"{item.nearest_station_name or '역'} 도보 {item.nearest_station_walk_min}분"
            if item.nearest_station_walk_min
            else (item.station_walk_snippets[0] if item.station_walk_snippets else "미확인")
        )
        if item.location_area:
            st_str += f"\n[dim]{item.location_area}[/]"
        price_str = (
            f"₩{item.total_price_krw:,}\n(₩{item.per_night_krw:,}/박)"
            if item.total_price_krw and item.per_night_krw
            else "-"
        )
        rating_str = f"★{item.rating_5} ({item.review_count or 0})" if item.rating_5 else "-"
        table.add_row(
            item.room_id,
            f"{escape(item.title[:36])}\n[dim]{escape(host_str)}[/]",
            f"{item.bathroom_status.value}\n[dim]{escape(item.bathroom_summary[:45])}[/]",
            st_str,
            f"{rating_str}\n{price_str}",
        )
    console.print(table)
    for note in batch.notes:
        console.print(f"[yellow]• {escape(note)}[/]")


@app.command("flights")
def flights_cmd(
    city: Annotated[str, typer.Option("--city", help="도착 도시 (tokyo, osaka, kyoto, fukuoka, sapporo 등)")] = "tokyo",
    origin: Annotated[str, typer.Option("--origin", help="출발 공항 IATA (예: ICN, ICN,GMP, PUS)")] = "ICN",
    arrival_id: Annotated[Optional[str], typer.Option("--arrival-id", help="도착 공항 직접 지정 (예: NRT, HND, KIX)")] = None,
    start_date: Annotated[str, typer.Option("--start-date", help="탐색 시작일 YYYY-MM-DD")] = "2027-01-04",
    end_date: Annotated[str, typer.Option("--end-date", help="탐색 종료일 YYYY-MM-DD")] = "2027-01-12",
    nights: Annotated[int, typer.Option("--nights", "-n", help="숙박 박수")] = 6,
    adults: Annotated[int, typer.Option("--adults", help="성인 인원")] = 1,
    nonstop: Annotated[bool, typer.Option("--nonstop/--include-stops", help="직항만 조회 여부")] = True,
    outbound_times: Annotated[Optional[str], typer.Option("--outbound-times", help="출발 시간대 필터 (예: 5,11 = 05~11시 출발)")] = None,
    return_times: Annotated[Optional[str], typer.Option("--return-times", help="귀국 출발 시간대 필터 (예: 12,23 = 12~23시 출발)")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="API 호출 없이 예상 쿼터와 딥링크만 확인")] = False,
    mock: Annotated[bool, typer.Option("--mock", help="Mock 항공권 데이터로 검증")] = False,
    force_refresh: Annotated[bool, typer.Option("--force-refresh", help="캐시 무시")] = False,
) -> None:
    """Google Flights(SerpApi) 왕복 최저가와 4대 항공권 딥링크를 날짜 구간별로 조회합니다."""
    settings = get_settings()
    cache = SQLiteCache(settings.cache_db_path)
    planner = TripPlannerService(settings, cache)
    report = asyncio.run(
        planner.search_flights(
            city=city,
            origin=origin,
            arrival_id=arrival_id,
            range_start=date.fromisoformat(start_date),
            range_end=date.fromisoformat(end_date),
            nights=nights,
            adults=adults,
            nonstop_only=nonstop,
            outbound_times=outbound_times,
            return_times=return_times,
            dry_run=dry_run,
            force_refresh=force_refresh,
            mock=mock,
        )
    )
    console.print(
        Panel.fit(
            f"항공권 탐색: {report.origin} → {report.destination} ({report.city.upper()}) | "
            f"{nights}박 · 성인 {adults}명 · {'직항만' if nonstop else '경유 포함'}\n"
            f"SerpApi 예정/실행: 예정 {report.serpapi_calls_planned}회 / 캐시 {report.serpapi_cache_hits}회 / 실행 {report.serpapi_calls_made}회"
        )
    )
    table = Table(title="날짜 구간별 왕복 항공권 최저가")
    table.add_column("출발 ~ 귀국", style="cyan")
    table.add_column("상태")
    table.add_column("최저가 (KRW / JPY)", justify="right", style="green")
    table.add_column("항공사 / 경유 / 소요")
    table.add_column("시세 수준")
    for w in report.windows:
        price_str = (
            f"₩{w.lowest_price_krw:,}\n(¥{w.lowest_price_jpy:,})"
            if w.lowest_price_krw and w.lowest_price_jpy
            else "-"
        )
        info = "-"
        if w.cheapest_offer:
            co = w.cheapest_offer
            info = f"{', '.join(co.airlines) or '-'} · {'직항' if co.stops == 0 else f'경유 {co.stops}회'}"
            if co.total_duration_min:
                info += f" · {co.total_duration_min}분"
        lvl = w.price_insights.price_level if w.price_insights and w.price_insights.price_level else "-"
        table.add_row(f"{w.outbound_date} ~ {w.return_date}", w.status, price_str, info, lvl)
    console.print(table)
    for note in report.notes:
        console.print(f"[dim]• {escape(note)}[/]")


@app.command("trip")
def trip_cmd(
    city: Annotated[str, typer.Option("--city", help="도시 (tokyo, osaka, kyoto, fukuoka, sapporo)")] = "tokyo",
    origin: Annotated[str, typer.Option("--origin", help="출발 공항 (예: ICN)")] = "ICN",
    arrival_id: Annotated[Optional[str], typer.Option("--arrival-id", help="도착 공항 직접 지정")] = None,
    priority_hub: Annotated[Optional[str], typer.Option("--priority-hub", help="우선 거점 (쉼표 구분)")] = None,
    start_date: Annotated[str, typer.Option("--start-date", help="탐색 시작일 YYYY-MM-DD")] = "2027-01-04",
    end_date: Annotated[str, typer.Option("--end-date", help="탐색 종료일 YYYY-MM-DD")] = "2027-01-12",
    nights: Annotated[int, typer.Option("--nights", "-n", help="숙박 박수")] = 6,
    adults: Annotated[int, typer.Option("--adults", help="성인 인원")] = 1,
    nonstop: Annotated[bool, typer.Option("--nonstop/--include-stops", help="직항만 조회")] = True,
    outbound_times: Annotated[Optional[str], typer.Option("--outbound-times", help="출발 시간대 필터 (예: 5,11)")] = None,
    return_times: Annotated[Optional[str], typer.Option("--return-times", help="귀국 출발 시간대 필터 (예: 12,23)")] = None,
    min_rating: Annotated[Optional[float], typer.Option("--min-rating", help="숙소 최소 평점(10점 기준)")] = 7.0,
    max_per_night_krw: Annotated[Optional[int], typer.Option("--max-per-night-krw", help="숙소 1박 최대 KRW")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="API 호출 없이 예상 쿼터만 확인")] = False,
    mock: Annotated[bool, typer.Option("--mock", help="Mock 항공+숙소 데이터로 검증")] = False,
) -> None:
    """날짜 구간별 [왕복 항공권 + N박 숙소 = 합산 총 여행경비]를 한 표로 비교합니다."""
    settings = get_settings()
    cache = SQLiteCache(settings.cache_db_path)
    stay_service = create_configured_service(settings, allow_interactive_cli_prompt=False)
    planner = TripPlannerService(settings, cache, stay_service=stay_service)
    hubs = [h.strip() for h in priority_hub.split(",") if h.strip()] if priority_hub else None
    report = asyncio.run(
        planner.compare_trip_windows(
            city=city,
            origin=origin,
            arrival_id=arrival_id,
            priority_hubs=hubs,
            range_start=date.fromisoformat(start_date),
            range_end=date.fromisoformat(end_date),
            nights=nights,
            adults=adults,
            nonstop_only=nonstop,
            outbound_times=outbound_times,
            return_times=return_times,
            min_rating=min_rating,
            max_stay_per_night_krw=max_per_night_krw,
            dry_run=dry_run,
            mock=mock,
        )
    )
    console.print(
        Panel.fit(
            f"항공+숙소 통합 비교: {report.origin} → {report.destination} ({report.city.upper()}) | "
            f"{report.range_start} ~ {report.range_end} ({report.nights}박)\n"
            f"SerpApi 예정: 총 {report.total_serpapi_calls_needed}회 "
            f"(항공 {report.flight_serpapi_calls_needed} + 숙소 {report.hotel_serpapi_calls_needed} | "
            f"캐시 히트 항공 {report.flight_cache_hits}, 숙소 {report.hotel_cache_hits}) | 실행 {report.serpapi_calls_made}회"
        )
    )
    table = Table(title="날짜 구간별 항공권 + 숙소 합산 총액 비교")
    table.add_column("일정 (박수)", style="cyan")
    table.add_column("공휴일 / 점수")
    table.add_column("항공권 최저가", justify="right")
    table.add_column("숙소 최저가 (N박)", justify="right")
    table.add_column("합산 총액", justify="right", style="bold green")
    table.add_column("최저 대비")
    for w in report.windows:
        hol = ", ".join(w.holiday_names) if w.holiday_names else "-"
        f_str = (
            f"₩{w.flight_price_krw:,}\n[dim]{escape(w.flight_airline or '')}[/]"
            if w.flight_price_krw is not None
            else "-"
        )
        s_str = (
            f"₩{w.stay_total_krw:,}\n[dim]{escape((w.stay_name or '')[:22])}[/]"
            if w.stay_total_krw is not None
            else "-"
        )
        c_str = f"₩{w.combined_total_krw:,}" if w.combined_total_krw is not None else "-"
        d_str = (
            "★ 최저"
            if w.delta_from_cheapest_krw == 0
            else (f"+₩{w.delta_from_cheapest_krw:,}" if w.delta_from_cheapest_krw else "-")
        )
        table.add_row(
            f"{w.checkin} ~ {w.checkout}\n({w.nights}박)",
            f"{hol}\n[dim]점수 {w.calendar_surge_score:.2f}[/]",
            f_str,
            s_str,
            c_str,
            d_str,
        )
    console.print(table)
    for note in report.notes:
        console.print(f"[dim]• {escape(note)}[/]")


@app.command("flight-matrix")
def flight_matrix_cmd(
    city: Annotated[str, typer.Option("--city", help="도착 도시 (tokyo, osaka 등)")] = "tokyo",
    origin: Annotated[str, typer.Option("--origin", help="출발 공항 IATA (예: ICN,GMP)")] = "ICN,GMP",
    arrival_id: Annotated[Optional[str], typer.Option("--arrival-id", help="도착 공항 직접 지정")] = None,
    start_date: Annotated[str, typer.Option("--start-date", help="탐색 시작일 YYYY-MM-DD")] = "2027-01-03",
    end_date: Annotated[str, typer.Option("--end-date", help="탐색 종료일 YYYY-MM-DD")] = "2027-01-11",
    min_nights: Annotated[int, typer.Option("--min-nights", help="최소 숙박 박수")] = 5,
    max_nights: Annotated[Optional[int], typer.Option("--max-nights", help="최대 숙박 박수")] = None,
    adults: Annotated[int, typer.Option("--adults", help="성인 인원")] = 1,
    nonstop: Annotated[bool, typer.Option("--nonstop/--include-stops", help="직항만 조회")] = True,
    outbound_times: Annotated[Optional[str], typer.Option("--outbound-times", help="출발 시간대 필터 (예: 5,11)")] = "5,11",
    return_times: Annotated[Optional[str], typer.Option("--return-times", help="귀국 출발 시간대 필터 (예: 12,23)")] = "12,23",
    max_offers_per_day: Annotated[int, typer.Option("--max-offers-per-day", help="날짜별 저장할 최저가 편수")] = 5,
    top_k: Annotated[int, typer.Option("--top-k", help="출력할 상위 조합 수")] = 10,
    deep_search: Annotated[bool, typer.Option("--deep-search", help="Google Flights deep_search 활성화")] = False,
    verify_roundtrip_top_k: Annotated[int, typer.Option("--verify-roundtrip-top-k", help="박수 층화 상위 K개 구간 왕복 검증")] = 0,
    verify_all_roundtrip: Annotated[bool, typer.Option("--verify-all-roundtrip", help="전 구간 왕복 검증 (정확해 탐색)")] = False,
    include_naver: Annotated[bool, typer.Option("--include-naver", help="네이버 항공권 로컬 브라우저 검증(SerpApi 0회)")] = False,
    target_area: Annotated[Optional[str], typer.Option("--target-area", help="공항 교통비 기준 숙소 권역 (예: shinjuku, ueno)")] = None,
    transit_mode: Annotated[str, typer.Option("--transit-mode", help="공항 교통비 모드 (express|budget|none)")] = "express",
    checked_baggage: Annotated[bool, typer.Option("--checked-baggage", help="위탁수하물 15kg 기준 추가비용 포함 비교")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="API 호출 없이 예상 편도 호출 수만 확인")] = False,
    force_refresh: Annotated[bool, typer.Option("--force-refresh", help="캐시 무시 후 가격 변동 갱신")] = False,
    mock: Annotated[bool, typer.Option("--mock", help="Mock 편도 데이터로 검증")] = False,
) -> None:
    """출발/귀국 편도(type=2)를 분리 조회해 JSON으로 저장하고 모든 N박 왕복 조합과 가격 변동을 계산합니다."""
    settings = get_settings()
    cache = SQLiteCache(settings.cache_db_path)
    svc = FlightMatrixService(settings, cache)
    snap = asyncio.run(
        svc.build_matrix(
            city=city,
            origin=origin,
            arrival_id=arrival_id,
            range_start=date.fromisoformat(start_date),
            range_end=date.fromisoformat(end_date),
            min_nights=min_nights,
            max_nights=max_nights,
            adults=adults,
            nonstop_only=nonstop,
            outbound_times=outbound_times,
            return_times=return_times,
            max_offers_per_day=max_offers_per_day,
            dry_run=dry_run,
            force_refresh=force_refresh,
            mock=mock,
            deep_search=deep_search,
            verify_roundtrip_top_k=verify_roundtrip_top_k,
            verify_all_roundtrip=verify_all_roundtrip,
            include_naver=include_naver,
        )
    )
    console.print(
        Panel.fit(
            f"편도 항공권 매트릭스: {snap.origin} ↔ {snap.destination} ({snap.range_start} ~ {snap.range_end}, 최소 {snap.min_nights}박)\n"
            f"시간대: 출발 {snap.outbound_times or '전체'} / 귀국 {snap.return_times or '전체'} | "
            f"SerpApi 예정 {snap.serpapi_calls_planned}회 / 캐시 {snap.serpapi_cache_hits}회 / 실행 {snap.serpapi_calls_made}회\n"
            f"JSON: {snap.json_path or '(dry_run 미저장)'}"
        )
    )
    if not dry_run:
        day_table = Table(title="날짜별 편도 최저가 (저장된 JSON)")
        day_table.add_column("구분", style="cyan")
        day_table.add_column("날짜")
        day_table.add_column("최저가 (KRW)", justify="right", style="green")
        day_table.add_column("직전 대비", justify="right")
        day_table.add_column("최저가 편명 / 시각")
        for label, bucket in [("출발", snap.outbound_days), ("귀국", snap.return_days)]:
            for iso, day in sorted(bucket.items()):
                p_str = f"₩{day.lowest_price_krw:,}" if day.lowest_price_krw else "-"
                d_str = (
                    f"{day.price_delta_krw:+,}"
                    if day.price_delta_krw
                    else ("변동없음" if day.previous_lowest_krw else "-")
                )
                top_str = (
                    f"{day.offers[0].airline} {day.offers[0].flight_number or ''} "
                    f"({day.offers[0].dep_airport} {day.offers[0].dep_time}→{day.offers[0].arr_airport} {day.offers[0].arr_time})"
                    if day.offers
                    else day.status
                )
                day_table.add_row(label, iso, p_str, d_str, escape(top_str))
        console.print(day_table)

        unified = svc.query_unified_fares(
            snap,
            target_area=target_area,
            transit_mode=transit_mode,
            require_checked_baggage=checked_baggage,
            top_k=top_k,
        )
        u_fares = unified.get("fares") or []
        combo_table = Table(
            title=f"통합 최저가 상위 {len(u_fares)}개 (교통:{transit_mode}, 수하물:{'15kg' if checked_baggage else '기본'}, API 추가 호출 0회)"
        )
        combo_table.add_column("일정 (박수)", style="cyan")
        combo_table.add_column("발권유형 / 결제")
        combo_table.add_column("항공가", justify="right")
        combo_table.add_column("공항교통", justify="right")
        combo_table.add_column("수하물", justify="right")
        combo_table.add_column("실총액", justify="right", style="bold green")
        combo_table.add_column("항공사 / 리스크")
        for f in u_fares:
            pay_lbl = f"카드({f.payment_note})" if f.payment_condition == "card_discount" else "일반"
            risk_lbl = f" [{f.risk_tag}]" if f.risk_tag else ""
            eff_krw = f.effective_total_krw if f.effective_total_krw is not None else f.total_price_krw
            combo_table.add_row(
                f"{f.outbound_date}~{f.return_date} ({f.nights}박)",
                escape(f"{f.ticketing_type}\n{pay_lbl}"),
                f"₩{f.total_price_krw:,}",
                f"₩{f.transit_rt_krw:,}" if f.transit_rt_krw else "-",
                f"₩{f.baggage_addon_krw:,}" if f.baggage_addon_krw else "-",
                f"₩{eff_krw:,}",
                escape(f"{', '.join(f.airlines)}{risk_lbl}"),
            )
        console.print(combo_table)

    for note in snap.notes:
        console.print(f"[dim]• {escape(note)}[/]")


@app.command("flight-query")
def flight_query_cmd(
    matrix_id: Annotated[Optional[str], typer.Option("--matrix-id", help="조회할 매트릭스 ID (생략 시 최신)")] = None,
    min_nights: Annotated[Optional[int], typer.Option("--min-nights", help="최소 박수 필터")] = None,
    max_nights: Annotated[Optional[int], typer.Option("--max-nights", help="최대 박수 필터")] = None,
    max_total_krw: Annotated[Optional[int], typer.Option("--max-total-krw", help="왕복 합산 상한 KRW")] = None,
    same_airline: Annotated[bool, typer.Option("--same-airline", help="동일 항공사 조합만")] = False,
    top_k: Annotated[int, typer.Option("--top-k", help="출력 건수")] = 10,
) -> None:
    """[API 호출 0회] 로컬에 저장된 편도 항공권 매트릭스 JSON에서 조건별 왕복 조합을 즉시 조회합니다."""
    settings = get_settings()
    cache = SQLiteCache(settings.cache_db_path)
    svc = FlightMatrixService(settings, cache)
    if not matrix_id:
        saved = svc.list_matrices()
        if not saved:
            console.print("[yellow]저장된 매트릭스가 없습니다. 먼저 `stayfinder flight-matrix`를 실행하세요.[/]")
            raise typer.Exit(code=1)
        matrix_id = str(saved[0]["matrix_id"])

    snap = svc.load_matrix(matrix_id)
    pairs = svc.query_combinations(
        snap,
        min_nights=min_nights,
        max_nights=max_nights,
        max_total_krw=max_total_krw,
        same_airline_only=same_airline,
        top_k=top_k,
    )
    combo_table = Table(title=f"로컬 항공 매트릭스 조회 ({snap.matrix_id} | API 0회)")
    combo_table.add_column("일정 (박수)", style="cyan")
    combo_table.add_column("합산 왕복가", justify="right", style="bold green")
    combo_table.add_column("가는 편")
    combo_table.add_column("오는 편")
    for p in pairs:
        o, r = p.outbound, p.inbound
        combo_table.add_row(
            f"{p.outbound_date} ~ {p.return_date} ({p.nights}박)",
            f"₩{p.total_price_krw:,}",
            escape(f"{o.airline} {o.flight_number or ''} {o.dep_airport} {o.dep_time}→{o.arr_airport} {o.arr_time} (₩{o.price_krw:,})"),
            escape(f"{r.airline} {r.flight_number or ''} {r.dep_airport} {r.dep_time}→{r.arr_airport} {r.arr_time} (₩{r.price_krw:,})"),
        )
    console.print(combo_table)


@app.command("rakuten-global")
def rakuten_global_cmd(
    city: Annotated[str, typer.Option("--city", help="도시 (tokyo, osaka, kyoto, fukuoka, sapporo 등)")] = "tokyo",
    checkin: Annotated[str, typer.Option("--checkin", help="체크인 YYYY-MM-DD")] = "2027-01-03",
    checkout: Annotated[str, typer.Option("--checkout", help="체크아웃 YYYY-MM-DD")] = "2027-01-08",
    adults: Annotated[int, typer.Option("--adults", help="성인 인원")] = 1,
    min_rating: Annotated[Optional[float], typer.Option("--min-rating", help="최소 평점(10점 기준)")] = 7.0,
    max_per_night_krw: Annotated[Optional[int], typer.Option("--max-per-night-krw", help="1박 최대 KRW")] = 60000,
    max_pages: Annotated[int, typer.Option("--max-pages", help="탐색할 최대 페이지 수 (1~5)")] = 3,
    confirmed_only: Annotated[bool, typer.Option("--confirmed-only/--include-unknown", help="욕실 및 화장실 있음 확정만")] = False,
    force_refresh: Annotated[bool, typer.Option("--force-refresh", help="캐시 무시 후 재조회")] = False,
) -> None:
    """[local_personal · SerpApi 0회] 글로벌 라쿠텐 트래블(travel.rakuten.com/kor/ko-kr/)에서 숙소를 검색합니다."""
    from core.providers.rakuten_global_browser import RakutenGlobalBrowserProvider

    ci = date.fromisoformat(checkin)
    co = date.fromisoformat(checkout)
    nights = (co - ci).days
    settings = get_settings()
    cache = SQLiteCache(settings.cache_db_path)

    async def _run():
        fx, _ = await fetch_live_jpy_to_krw_rate(cache, fallback_rate=settings.jpy_to_krw_rate)
        q = SearchQuery(
            date_window=DateWindowSpec(range_start=ci, range_end=co, nights=nights),
            location=LocationFilter(city=city.lower()),
            room=RoomFilter(
                adults=adults,
                min_rating=min_rating,
                max_per_night_krw=max_per_night_krw,
                exclude_guesthouses=True,
            ),
            mode=ExecutionMode.LOCAL_PERSONAL,
            jpy_to_krw_rate=fx,
        )
        stay = DateStay(checkin=ci, checkout=co, nights=nights)
        prov = RakutenGlobalBrowserProvider(
            settings, cache, allow_interactive_cli_prompt=True
        )
        return await prov.search(
            q, stay, max_pages=max(1, min(max_pages, 5)), force_refresh=force_refresh
        )

    offers = asyncio.run(_run())
    filtered = []
    for off in offers:
        if not off.is_private_room or off.bathroom_status.value == "shared_excluded":
            continue
        if confirmed_only and off.bathroom_status.value != "confirmed_private":
            continue
        if min_rating is not None and (off.rating is None or off.rating < min_rating):
            continue
        if max_per_night_krw is not None and off.price.per_night_krw > max_per_night_krw:
            continue
        filtered.append(off)
    filtered.sort(key=lambda o: o.price.total_price_krw)

    table = Table(
        title=f"라쿠텐 트래블(글로벌) {city.upper()} {ci}~{co} ({nights}박) | 원본 {len(offers)} → 조건충족 {len(filtered)}건 (SerpApi 0회)"
    )
    table.add_column("숙소명 / 권역", style="bold")
    table.add_column("총액 / 1박", justify="right", style="green")
    table.add_column("평점", justify="center")
    table.add_column("욕실 판정")
    table.add_column("역 도보")
    table.add_column("링크", overflow="fold")
    for o in filtered[:20]:
        st = (
            f"{o.parsed_station_name} {o.parsed_station_walk_minutes}분"
            if o.parsed_station_name and o.parsed_station_walk_minutes
            else (o.station_walk_text or "-")
        )
        r_str = f"{o.rating:.1f} ({o.review_count or 0})" if o.rating else "-"
        table.add_row(
            escape(f"{o.raw_name}\n{o.area_name or ''}"),
            f"₩{o.price.total_price_krw:,}\n(₩{o.price.per_night_krw:,}/박)",
            r_str,
            o.bathroom_status.value,
            escape(st),
            escape(o.deeplink_url),
        )
    console.print(table)


@app.command("naver-flights")
def naver_flights_cmd(
    city: Annotated[str, typer.Option("--city", help="도착 도시 (tokyo, osaka 등)")] = "tokyo",
    origin: Annotated[str, typer.Option("--origin", help="출발 공항 (예: ICN,GMP)")] = "ICN,GMP",
    arrival_id: Annotated[Optional[str], typer.Option("--arrival-id", help="도착 공항 직접 지정")] = None,
    outbound_date: Annotated[str, typer.Option("--outbound-date", help="출발일 YYYY-MM-DD")] = "2027-01-03",
    return_date: Annotated[str, typer.Option("--return-date", help="귀국일 YYYY-MM-DD")] = "2027-01-09",
    adults: Annotated[int, typer.Option("--adults", help="성인 인원")] = 1,
    nonstop: Annotated[bool, typer.Option("--nonstop/--include-stops", help="직항만 조회")] = True,
    outbound_times: Annotated[Optional[str], typer.Option("--outbound-times", help="출발 시간대 필터 (예: 5,11)")] = None,
    return_times: Annotated[Optional[str], typer.Option("--return-times", help="귀국 시간대 필터 (예: 12,23)")] = None,
    include_card_discounts: Annotated[bool, typer.Option("--include-card-discounts/--unconditional-only", help="카드할인 운임 포함 여부")] = True,
    max_offers: Annotated[int, typer.Option("--max-offers", help="최대 표시 건수")] = 8,
    force_refresh: Annotated[bool, typer.Option("--force-refresh", help="캐시 무시 후 재조회")] = False,
    mock: Annotated[bool, typer.Option("--mock", help="Mock 데이터로 검증")] = False,
) -> None:
    """[local_personal · SerpApi 0회] 네이버 항공권 왕복 최저가를 조회합니다(일반/카드할인 분리)."""
    from core.providers.naver_flights_browser import NaverFlightsBrowserProvider

    out_d = date.fromisoformat(outbound_date)
    ret_d = date.fromisoformat(return_date)
    settings = get_settings()
    cache = SQLiteCache(settings.cache_db_path)

    async def _run():
        fx = settings.jpy_to_krw_rate
        if not mock:
            fx, _ = await fetch_live_jpy_to_krw_rate(cache, fallback_rate=settings.jpy_to_krw_rate)
        prov = NaverFlightsBrowserProvider(settings, cache, allow_interactive_cli_prompt=True)
        return await prov.search_roundtrip_window(
            city=city,
            origin=origin,
            arrival_id=arrival_id,
            outbound_date=out_d,
            return_date=ret_d,
            adults=adults,
            nonstop_only=nonstop,
            outbound_times=outbound_times,
            return_times=return_times,
            include_card_discounts=include_card_discounts,
            jpy_to_krw_rate=fx,
            max_offers=max_offers,
            force_refresh=force_refresh,
            mock=mock,
        )

    fares, from_cache, note = asyncio.run(_run())
    table = Table(
        title=f"네이버 항공권 {city.upper()} {out_d}~{ret_d} | {len(fares)}건 (캐시:{from_cache}, SerpApi 0회)"
    )
    table.add_column("총액 (KRW)", justify="right", style="bold green")
    table.add_column("결제 조건")
    table.add_column("항공사")
    table.add_column("출발편")
    table.add_column("귀국편")
    table.add_column("수하물")
    for f in fares:
        pay_str = f"카드할인({f.payment_note})" if f.payment_condition == "card_discount" else "일반"
        table.add_row(
            f"₩{f.total_price_krw:,}",
            escape(pay_str),
            escape(", ".join(f.airlines)),
            escape(f.outbound_summary),
            escape(f.return_summary or "-"),
            escape(f.baggage_note or "-"),
        )
    console.print(table)
    if note:
        console.print(f"[yellow]{escape(note)}[/yellow]")


if __name__ == "__main__":
    app()
