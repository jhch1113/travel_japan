"""Japanese statutory public holidays, substitute holidays, and hotel night surge scoring."""

from __future__ import annotations

from datetime import date, timedelta
import math


def _nth_monday(year: int, month: int, n: int) -> date:
    first = date(year, month, 1)
    offset = (0 - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def _vernal_equinox_day(year: int) -> int:
    # Standard astronomical approximation valid 1980-2099 for Japan Standard Time
    return int(math.floor(20.8431 + 0.242194 * (year - 1980) - math.floor((year - 1980) / 4)))


def _autumnal_equinox_day(year: int) -> int:
    return int(math.floor(23.2488 + 0.242194 * (year - 1980) - math.floor((year - 1980) / 4)))


def get_japan_holidays_for_year(year: int) -> dict[date, str]:
    """Return mapping of date -> Korean/Japanese holiday label for a given year."""
    holidays: dict[date, str] = {
        date(year, 1, 1): "원단/설날(元日)",
        _nth_monday(year, 1, 2): "성인의 날(成人の日)",
        date(year, 2, 11): "건국기념의 날(建国記念の日)",
        date(year, 2, 23): "천황탄생일(天皇誕生日)",
        date(year, 3, _vernal_equinox_day(year)): "춘분의 날(春分の日)",
        date(year, 4, 29): "쇼와의 날(昭和の日)",
        date(year, 5, 3): "헌법기념일(憲法記念日)",
        date(year, 5, 4): "녹색의 날(みどりの日)",
        date(year, 5, 5): "어린이날(こどもの日)",
        _nth_monday(year, 7, 3): "바다의 날(海の日)",
        date(year, 8, 11): "산의 날(山の日)",
        _nth_monday(year, 9, 3): "경로의 날(敬老の日)",
        date(year, 9, _autumnal_equinox_day(year)): "추분의 날(秋分の日)",
        _nth_monday(year, 10, 2): "스포츠의 날(スポーツの日)",
        date(year, 11, 3): "문화의 날(文化の日)",
        date(year, 11, 23): "근로감사의 날(勤労感謝の日)",
    }

    # Substitute holiday (振替休日): if a holiday falls on Sunday, next non-holiday weekday becomes substitute
    base_dates = sorted(holidays.keys())
    for d in base_dates:
        if d.weekday() == 6:  # Sunday
            candidate = d + timedelta(days=1)
            while candidate in holidays:
                candidate += timedelta(days=1)
            holidays[candidate] = f"대체휴일(振替休日: {holidays[d]})"

    # Special travel peak periods (연말연시 산가니치 / 오봉)
    holidays.setdefault(date(year, 1, 2), "연시 연휴(正月三が日)")
    holidays.setdefault(date(year, 1, 3), "연시 연휴(正月三が日)")
    for d_day in (29, 30, 31):
        holidays.setdefault(date(year, 12, d_day), "연말 귀성·여행 성수기(年末年始)")

    return holidays


def get_holiday_name(d: date) -> str | None:
    return get_japan_holidays_for_year(d.year).get(d)


def is_non_workday(d: date) -> bool:
    """True if Saturday, Sunday, or Japanese holiday/New Year break."""
    return d.weekday() in (5, 6) or get_holiday_name(d) is not None


def score_stay_calendar_surge(checkin: date, checkout: date) -> tuple[list[str], int, float]:
    """Evaluate holiday labels, peak night count, and surge score for [checkin, checkout).

    Japanese hotel pricing peaks on nights *preceding* a non-workday (e.g., Friday night,
    Saturday night, or Sunday night before a Monday national holiday like Coming of Age Day).
    """
    nights = max(1, (checkout - checkin).days)
    holiday_labels: list[str] = []
    seen_labels: set[str] = set()
    peak_nights = 0
    total_score = 0.0

    # Check holidays touching stay nights AND checkout morning
    for offset in range(nights + 1):
        d = checkin + timedelta(days=offset)
        h_name = get_holiday_name(d)
        if h_name and h_name not in seen_labels:
            seen_labels.add(h_name)
            holiday_labels.append(f"{d.strftime('%m/%d')} {h_name}")

    for offset in range(nights):
        night = checkin + timedelta(days=offset)
        next_morning = night + timedelta(days=1)

        # Ultra-peak seasons: Dec 29 - Jan 2, Golden Week May 2-5, Obon Aug 12-15
        is_ultra_peak = (
            (night.month == 12 and night.day >= 29)
            or (night.month == 1 and night.day <= 2)
            or (night.month == 5 and 2 <= night.day <= 5)
            or (night.month == 8 and 12 <= night.day <= 15)
        )

        if is_ultra_peak:
            peak_nights += 1
            total_score += 1.4
        elif night.weekday() == 5 or (get_holiday_name(next_morning) is not None and next_morning.weekday() != 6):
            # Saturday night OR night before a national holiday (e.g. Sun Jan 10 before Mon Jan 11 Adult's Day!)
            peak_nights += 1
            total_score += 1.0
        elif is_non_workday(next_morning):
            # Friday night before regular weekend
            peak_nights += 1
            total_score += 0.55
        elif get_holiday_name(night) is not None:
            # Final evening of holiday (next day is regular workday, moderate demand)
            total_score += 0.2

    return holiday_labels, peak_nights, round(total_score, 2)
