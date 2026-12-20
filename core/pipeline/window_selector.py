"""Smart sliding date-window selector combining Japanese holiday calendar + free Rakuten baseline quotes."""

from __future__ import annotations

import statistics

from core.calendar.jp_holidays import score_stay_calendar_surge
from core.models.offer import BathroomStatus, PlatformOffer
from core.models.query import DateStay, SearchQuery
from core.models.result import WindowQuote


def evaluate_sliding_windows(
    query: SearchQuery,
    baseline_offers_by_checkin: dict[str, list[PlatformOffer]] | None = None,
) -> tuple[list[WindowQuote], list[DateStay]]:
    """Rank all sliding date windows and choose the Top-K most economical windows for deep OTA search."""
    all_stays = query.date_window.iter_stays()
    baseline_map = baseline_offers_by_checkin or {}

    quotes: list[WindowQuote] = []
    for stay in all_stays:
        holidays, peak_nights, surge_score = score_stay_calendar_surge(
            stay.checkin, stay.checkout
        )
        raw_offers = baseline_map.get(stay.checkin.isoformat(), [])
        eligible_totals = [
            o.price.total_price_jpy
            for o in raw_offers
            if o.is_private_room and o.bathroom_status != BathroomStatus.SHARED_EXCLUDED
        ]

        sample_min = min(eligible_totals) if eligible_totals else None
        sample_med = (
            int(round(statistics.median(eligible_totals))) if eligible_totals else None
        )

        quotes.append(
            WindowQuote(
                checkin=stay.checkin,
                checkout=stay.checkout,
                nights=stay.nights,
                holiday_names=holidays,
                weekend_or_holiday_nights=peak_nights,
                calendar_surge_score=surge_score,
                rakuten_sample_min_jpy=sample_min,
                rakuten_sample_median_jpy=sample_med,
                selected_for_deep_search=False,
            )
        )

    top_k = query.date_window.smart_top_k_windows
    if top_k is None or top_k >= len(quotes):
        ranked_indices = list(range(len(quotes)))
    else:
        # Rank primarily by free Rakuten sample median/min when available, otherwise by calendar_surge_score
        ranked_indices = sorted(
            range(len(quotes)),
            key=lambda idx: (
                quotes[idx].rakuten_sample_min_jpy
                if quotes[idx].rakuten_sample_min_jpy is not None
                else 10**9,
                quotes[idx].rakuten_sample_median_jpy
                if quotes[idx].rakuten_sample_median_jpy is not None
                else 10**9,
                quotes[idx].calendar_surge_score,
                quotes[idx].checkin,
            ),
        )[:top_k]

    selected_set = set(ranked_indices)
    selected_stays: list[DateStay] = []
    for idx, q in enumerate(quotes):
        if idx in selected_set:
            q.selected_for_deep_search = True
            selected_stays.append(all_stays[idx])

    return quotes, selected_stays
