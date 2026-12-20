"""JSON, CSV, and Markdown report exporters for SearchReport."""

from __future__ import annotations

import csv
import io
from pathlib import Path
from typing import Literal

from core.models.result import MergedStay, SearchReport


ExportFormat = Literal["json", "csv", "md"]


def render_json_report(report: SearchReport) -> str:
    return report.model_dump_json(indent=2)


def render_csv_report(report: SearchReport) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "rank",
            "list_type",
            "canonical_name",
            "canonical_name_ja",
            "checkin",
            "checkout",
            "nights",
            "best_provider",
            "best_total_jpy",
            "best_total_krw",
            "best_per_night_jpy",
            "max_platform_spread_jpy",
            "bathroom_status",
            "location_precision",
            "nearest_station",
            "station_walk_min",
            "station_dist_m",
            "convenience_400m",
            "supermarket_400m",
            "nearest_shop_dist_m",
            "priority_hub_note",
            "all_platform_offers",
            "login_context",
            "price_basis",
            "best_deeplink_url",
        ]
    )

    def _write_stays(stays: list[MergedStay], list_type: str) -> None:
        for idx, s in enumerate(stays, start=1):
            best_offer = s.offers[0] if s.offers else None
            offers_str = " | ".join(
                f"{o.provider.value}:¥{o.price.total_price_jpy:,}(₩{o.price.total_price_krw:,})"
                for o in s.offers
            )
            writer.writerow(
                [
                    idx,
                    list_type,
                    s.canonical_name,
                    s.canonical_name_ja or "",
                    s.checkin.isoformat(),
                    s.checkout.isoformat(),
                    s.nights,
                    s.best_provider.value,
                    s.best_total_jpy,
                    s.best_total_krw,
                    s.best_per_night_jpy,
                    s.max_platform_spread_jpy,
                    s.bathroom_status.value,
                    s.location_precision.value,
                    s.nearby.nearest_station_name or "",
                    s.nearby.estimated_station_walk_minutes or "",
                    s.nearby.nearest_station_distance_m or "",
                    s.nearby.convenience_count_within_400m,
                    s.nearby.supermarket_count_within_400m,
                    s.nearby.nearest_convenience_or_mart_distance_m or "",
                    s.nearby.priority_hub_access_note or "",
                    offers_str,
                    best_offer.login_context.value if best_offer else "",
                    best_offer.price.price_basis_label if best_offer else "",
                    s.best_deeplink_url,
                ]
            )

    _write_stays(report.recommended_stays, "confirmed_private")
    _write_stays(report.review_unknown_bathroom_stays, "review_unknown_bath")
    return buf.getvalue()


def render_markdown_report(
    report: SearchReport,
    *,
    max_stays: int | None = None,
    max_unknown_stays: int | None = None,
) -> str:
    q = report.query
    lines: list[str] = [
        f"# 일본 숙소 최저가 비교 리포트 ({q.location.city.upper()})",
        "",
        f"- **실행 모드**: `{q.mode.value}` {'(Mock)' if q.mock else ''}",
        f"- **탐색 기간**: `{q.date_window.range_start}` ~ `{q.date_window.range_end}` ({q.date_window.nights}박 슬라이딩 윈도우)",
        f"- **인원 / 조건**: 성인 {q.room.adults}명 / 독실 필수(`{q.room.private_room_only}`) / 전용 욕실 필수(`{q.room.private_bathroom_only}`)",
        f"- **적용 환율**: `1 JPY = {q.jpy_to_krw_rate} KRW`",
        f"- **필터 제외 통계**: 도미토리·캡슐·공용욕실 제외 `{report.excluded_shared_count}`건 / 역·편의점 거리 미달 제외 `{report.excluded_location_count}`건",
        "",
    ]

    if report.windows:
        lines.extend(
            [
                "## 1. 날짜 구간별 최저가 비교",
                "",
                "| 선택 | 체크인 ~ 체크아웃 | 공휴일·연휴 | 성수기 점수 | 라쿠텐 최저(참고) | 병합 실질 최저가 | 최저가 숙소 |",
                "| :---: | :--- | :--- | :---: | ---: | ---: | :--- |",
            ]
        )
        for w in report.windows:
            sel = "★" if w.selected_for_deep_search else ""
            hols = ", ".join(w.holiday_names) if w.holiday_names else "-"
            rak_min = (
                f"¥{w.rakuten_sample_min_jpy:,}"
                if w.rakuten_sample_min_jpy is not None
                else "-"
            )
            best_total = (
                f"¥{w.best_merged_total_jpy:,} (₩{w.best_merged_total_krw:,})"
                if w.best_merged_total_jpy is not None
                else "-"
            )
            stay_label = (
                f"{w.best_stay_name} (`{w.best_provider.value}`)"
                if w.best_stay_name and w.best_provider
                else "-"
            )
            lines.append(
                f"| {sel} | `{w.checkin}` ~ `{w.checkout}` | {hols} | {w.calendar_surge_score:.2f} | {rak_min} | {best_total} | {stay_label} |"
            )
        lines.append("")

    total_rec = len(report.recommended_stays)
    visible_stays = (
        report.recommended_stays[: max(1, max_stays)]
        if max_stays is not None
        else report.recommended_stays
    )
    if max_stays is not None and len(visible_stays) < total_rec:
        rec_header = f"## 2. 조건 충족 추천 숙소 (`confirmed_private`, 총 {total_rec}건 중 상위 {len(visible_stays)}건)"
    else:
        rec_header = f"## 2. 조건 충족 추천 숙소 (`confirmed_private`, 총 {total_rec}건)"
    lines.append(rec_header)
    lines.append("")

    if not visible_stays:
        lines.append("_조건을 만족하는 추천 숙소가 없습니다._")
        lines.append("")
    else:
        lines.extend(
            [
                "| 순위 | 숙소명 | 일정 | 최저가 총액 (1박) | 플랫폼별 비교 | 역 도보 / 편의점·마트(400m) | 가격 기준 / 로그인 컨텍스트 |",
                "| ---: | :--- | :--- | ---: | :--- | :--- | :--- |",
            ]
        )
        for idx, s in enumerate(visible_stays, start=1):
            best_off = s.offers[0]
            name_cell = f"**[{s.canonical_name}]({s.best_deeplink_url})**"
            if s.canonical_name_ja and s.canonical_name_ja != s.canonical_name:
                name_cell += f"<br><small>{s.canonical_name_ja}</small>"
            if s.location_precision.value == "approximate":
                name_cell += "<br>`좌표:approximate`"

            offers_cmp = "<br>".join(
                f"`{o.provider.value}`: ¥{o.price.total_price_jpy:,}"
                + (
                    f" (-¥{o.price.member_discount_jpy:,} 회원가)"
                    if o.price.member_discount_jpy > 0
                    else ""
                )
                for o in s.offers
            )
            st_info = (
                f"{s.nearby.nearest_station_name or '역'} 도보 {s.nearby.estimated_station_walk_minutes or '?'}분"
                f" ({s.nearby.nearest_station_distance_m or '?'}m)"
            )
            shop_info = (
                f"편의점 {s.nearby.convenience_count_within_400m} / 마트 {s.nearby.supermarket_count_within_400m}"
            )
            if s.nearby.nearest_convenience_or_mart_distance_m is not None:
                shop_info += f" (최단 {s.nearby.nearest_convenience_or_mart_distance_m}m)"
            hub_badge = (
                f"<br>`{s.nearby.priority_hub_access_note}`"
                if s.nearby.priority_hub_access_note
                else ""
            )

            price_cell = (
                f"**¥{s.best_total_jpy:,}**<br>₩{s.best_total_krw:,}<br>"
                f"<small>(1박 ¥{s.best_per_night_jpy:,})</small>"
            )
            basis_cell = (
                f"{best_off.price.price_basis_label}<br>`{best_off.login_context.value}`"
            )
            lines.append(
                f"| {idx} | {name_cell} | `{s.checkin}`~`{s.checkout}` | {price_cell} | {offers_cmp} | {st_info}<br>{shop_info}{hub_badge} | {basis_cell} |"
            )
        lines.append("")

    if report.review_unknown_bathroom_stays:
        total_unk = len(report.review_unknown_bathroom_stays)
        visible_unk = (
            report.review_unknown_bathroom_stays[: max(1, max_unknown_stays)]
            if max_unknown_stays is not None
            else report.review_unknown_bathroom_stays
        )
        unk_title = (
            f"## 3. 별도 검토 목록 (`bathroom_status=unknown`, 총 {total_unk}건 중 상위 {len(visible_unk)}건)"
            if (max_unknown_stays is not None and len(visible_unk) < total_unk)
            else f"## 3. 별도 검토 목록 (`bathroom_status=unknown`, 총 {total_unk}건)"
        )
        lines.extend(
            [
                unk_title,
                "",
                "> 공용 욕실 키워드는 없으나 객실 내 전용 욕실 여부가 API 텍스트만으로 확정되지 않은 후보입니다. 예약 전 상세 페이지를 확인하세요.",
                "",
                "| 숙소명 | 일정 | 최저가 | 플랫폼 | 객실 설명 |",
                "| :--- | :--- | ---: | :--- | :--- |",
            ]
        )
        for s in visible_unk:
            off = s.offers[0]
            lines.append(
                f"| [{s.canonical_name}]({s.best_deeplink_url}) | `{s.checkin}`~`{s.checkout}` | ¥{s.best_total_jpy:,} (₩{s.best_total_krw:,}) | `{s.best_provider.value}` | {off.room_type_text} |"
            )
        lines.append("")

    return "\n".join(lines)


def export_report(
    report: SearchReport,
    output_path: str | Path,
    fmt: ExportFormat | None = None,
) -> Path:
    """Write SearchReport to disk in json, csv, or md format based on extension or explicit `fmt`."""
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    resolved_fmt: ExportFormat
    if fmt is not None:
        resolved_fmt = fmt
    else:
        ext = path.suffix.lower().lstrip(".")
        if ext == "json":
            resolved_fmt = "json"
        elif ext == "csv":
            resolved_fmt = "csv"
        elif ext in ("md", "markdown"):
            resolved_fmt = "md"
        else:
            raise ValueError(
                f"출력 파일 확장자({path.suffix})로 포맷을 추론할 수 없습니다. (.json, .csv, .md 사용)"
            )

    if resolved_fmt == "json":
        content = render_json_report(report)
    elif resolved_fmt == "csv":
        content = render_csv_report(report)
    else:
        content = render_markdown_report(report)

    path.write_text(content, encoding="utf-8")
    return path
