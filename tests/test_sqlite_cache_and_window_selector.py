"""Unit tests for SQLite TTL cache secret stripping and Tokyo Jan 2027 holiday smart window selection."""

from datetime import date
from pathlib import Path

from core.cache.sqlite_cache import SQLiteCache, make_cache_key
from core.models.query import load_preset_yaml
from core.pipeline.window_selector import evaluate_sliding_windows


def test_sqlite_cache_strips_secrets_and_enforces_ttl(tmp_path: Path) -> None:
    key1 = make_cache_key(
        "serpapi",
        {"q": "Tokyo", "checkin": "2027-01-04", "api_key": "SECRET_1"},
    )
    key2 = make_cache_key(
        "serpapi",
        {"checkin": "2027-01-04", "q": "Tokyo", "api_key": "DIFFERENT_SECRET_2"},
    )
    # Secret API keys must not affect parameter hash or be persisted
    assert key1 == key2

    cache = SQLiteCache(tmp_path / "test_cache.sqlite")
    cache.set(key1, "serpapi", {"hotels": [1, 2, 3]}, ttl_seconds=60, now=1000.0)

    assert cache.has_valid(key1, now=1030.0) is True
    assert cache.get(key1, now=1030.0) == {"hotels": [1, 2, 3]}

    # Expired after 60s
    assert cache.has_valid(key1, now=1061.0) is False
    assert cache.get(key1, now=1061.0) is None


def test_tokyo_2027_jan_preset_sliding_windows_and_holiday_avoidance() -> None:
    preset_path = Path(__file__).resolve().parents[1] / "presets" / "tokyo_2027_jan.yaml"
    query = load_preset_yaml(preset_path)

    stays = query.date_window.iter_stays()
    # 2027-01-03..07, 04..08, 05..09, 06..10, 07..11, 08..12 -> 6 windows of 4 nights
    assert len(stays) == 6
    assert stays[0].checkin == date(2027, 1, 3)
    assert stays[0].checkout == date(2027, 1, 7)
    assert stays[-1].checkin == date(2027, 1, 8)
    assert stays[-1].checkout == date(2027, 1, 12)

    quotes, selected = evaluate_sliding_windows(query)
    assert len(selected) == 3

    selected_checkins = {s.checkin for s in selected}
    # Weekday windows (Jan 3..7 and Jan 4..8) avoid the Jan 9-11 Coming of Age Day 3-day weekend surge!
    assert date(2027, 1, 4) in selected_checkins
    assert date(2027, 1, 3) in selected_checkins
    # Jan 8..12 spans Fri + Sat + Sun(before Mon holiday) -> highest surge score, must NOT be in Top-3
    assert date(2027, 1, 8) not in selected_checkins

    # Verify Coming of Age Day (2027-01-11 成人の日) was detected on late windows
    jan8_quote = next(q for q in quotes if q.checkin == date(2027, 1, 8))
    assert any("성인의 날" in h for h in jan8_quote.holiday_names)
    assert jan8_quote.calendar_surge_score > quotes[1].calendar_surge_score
