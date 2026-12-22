"""Flight search & combined Flight+Stay trip window comparison service.

Zero dependencies on `interfaces/` or UI frameworks.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any

import httpx

from core.cache.sqlite_cache import SQLiteCache
from core.calendar.jp_holidays import score_stay_calendar_surge
from core.config import AppSettings
from core.models.flight import (
    FlightSearchReport,
    FlightWindowResult,
    TripComparisonReport,
    TripWindowSummary,
)
from core.models.query import (
    DateStay,
    DateWindowSpec,
    ExecutionMode,
    LocationFilter,
    RoomFilter,
    SearchQuery,
)
from core.pricing.airport_transit import estimate_airport_transit
from core.pricing.fx_rate import fetch_live_jpy_to_krw_rate
from core.providers.serpapi_flights import (
    SerpApiFlightsProvider,
    build_flight_deeplinks,
    normalize_origin_code,
    resolve_arrival_meta,
)
from core.services.flight_matrix_service import FlightMatrixService
from core.services.search_service import StaySearchService


class TripPlannerService:
    """Combines Google Flights (SerpApi) with StayFinderService across sliding date windows."""

    def __init__(
        self,
        settings: AppSettings,
        cache: SQLiteCache,
        flights_provider: SerpApiFlightsProvider | None = None,
        stay_service: StaySearchService | None = None,
        matrix_service: FlightMatrixService | None = None,
    ) -> None:
        self.settings = settings
        self.cache = cache
        self.flights_provider = flights_provider or SerpApiFlightsProvider(settings, cache)
        self.stay_service = stay_service
        self.matrix_service = matrix_service or FlightMatrixService(
            settings, cache, flights_provider=self.flights_provider
        )

    def _lookup_matrix_window_flights(
        self,
        *,
        origin: str,
        destination: str,
        adults: int,
        nonstop_only: bool,
        outbound_times: str | None,
        return_times: str | None,
        max_flight_price_krw: int | None,
        stays: list[DateStay],
    ) -> dict[str, dict[str, Any]]:
        """Reuse saved one-way flight matrix snapshots for exact matching windows (0 API calls)."""
        matched: dict[str, dict[str, Any]] = {}
        try:
            saved_list = self.matrix_service.list_matrices()
        except Exception:  # noqa: BLE001
            return matched

        now_utc = datetime.now(timezone.utc)
        ttl_sec = int(getattr(self.settings, "flight_cache_ttl_seconds", 3600))
        req_out_t = outbound_times or None
        req_ret_t = return_times or None
        for entry in saved_list:
            mid = entry.get("matrix_id")
            if not mid:
                continue
            try:
                snap = self.matrix_service.load_matrix(str(mid))
            except Exception:  # noqa: BLE001
                continue
            if (
                snap.origin != origin
                or snap.destination != destination
                or snap.adults != adults
                or snap.nonstop_only != nonstop_only
                or (snap.outbound_times or None) != req_out_t
                or (snap.return_times or None) != req_ret_t
            ):
                continue

            # Enforce flight TTL so stale matrix JSONs are NOT silently reused as live
            snap_dt = snap.updated_at
            if snap_dt.tzinfo is None:
                snap_dt = snap_dt.replace(tzinfo=timezone.utc)
            if (now_utc - snap_dt).total_seconds() > ttl_sec:
                continue

            unified = self.matrix_service.query_unified_fares(
                snap,
                max_total_krw=max_flight_price_krw,
                include_card_discounts=False,
                transit_mode="none",
                sort_by_effective=False,
                top_k=500,
            )
            best_by_pair: dict[tuple[str, str], Any] = {}
            for fare in unified["fares"]:
                pk = (fare.outbound_date.isoformat(), fare.return_date.isoformat())
                prev = best_by_pair.get(pk)
                if prev is None or fare.total_price_krw < prev.total_price_krw:
                    best_by_pair[pk] = fare

            for st in stays:
                ci_key = st.checkin.isoformat()
                if ci_key in matched:
                    continue
                co_key = st.checkout.isoformat()
                best_fare = best_by_pair.get((ci_key, co_key))
                if best_fare is None:
                    continue
                dur_sum: int | None = None
                if best_fare.ticketing_type.startswith("oneway_split"):
                    od_day = snap.outbound_days.get(ci_key)
                    rd_day = snap.return_days.get(co_key)
                    if od_day and rd_day and od_day.offers and rd_day.offers:
                        o_match = next(
                            (
                                lg
                                for lg in od_day.offers
                                if lg.airline == best_fare.airlines[0]
                            ),
                            od_day.offers[0],
                        )
                        r_match = next(
                            (
                                lg
                                for lg in rd_day.offers
                                if lg.airline == best_fare.airlines[-1]
                            ),
                            rd_day.offers[0],
                        )
                        if o_match.duration_min is not None and r_match.duration_min is not None:
                            dur_sum = o_match.duration_min + r_match.duration_min
                matched[ci_key] = {
                    "price_krw": best_fare.total_price_krw,
                    "price_jpy": best_fare.total_price_jpy,
                    "airline": " / ".join(best_fare.airlines),
                    "stops": 0 if nonstop_only else best_fare.stops,
                    "duration_min": dur_sum,
                    "arr_airport": best_fare.arrival_airport,
                    "dep_return_airport": best_fare.return_airport,
                    "ticketing_type": best_fare.ticketing_type,
                    "source_site": best_fare.source_site,
                    "matrix_id": snap.matrix_id,
                }
            if len(matched) == len(stays):
                break
        return matched

    async def _resolve_fx_rate(
        self, *, use_live_fx: bool, mock: bool, force_refresh: bool
    ) -> float:
        if not use_live_fx or mock:
            return self.settings.jpy_to_krw_rate
        rate, _source = await fetch_live_jpy_to_krw_rate(
            self.cache,
            fallback_rate=self.settings.jpy_to_krw_rate,
            force_refresh=force_refresh,
        )
        return rate

    async def search_flights(
        self,
        *,
        city: str = "tokyo",
        origin: str = "ICN",
        arrival_id: str | None = None,
        range_start: date,
        range_end: date,
        nights: int,
        adults: int = 1,
        nonstop_only: bool = True,
        max_stops: int | None = None,
        outbound_times: str | None = None,
        return_times: str | None = None,
        max_price_krw: int | None = None,
        use_live_fx: bool = True,
        dry_run: bool = False,
        force_refresh: bool = False,
        mock: bool = False,
        max_offers_per_window: int = 5,
        deep_search: bool = False,
    ) -> FlightSearchReport:
        """Search round-trip Google Flights across all sliding windows in `[range_start, range_end]`."""
        window_spec = DateWindowSpec(
            range_start=range_start,
            range_end=range_end,
            nights=nights,
            smart_top_k_windows=None,
        )
        stays = window_spec.iter_stays()
        norm_origin = normalize_origin_code(origin)
        arr_meta = resolve_arrival_meta(city, arrival_id)
        eff_arrival = arr_meta["arrival_id"]
        fx_rate = await self._resolve_fx_rate(
            use_live_fx=use_live_fx, mock=mock, force_refresh=force_refresh
        )

        planned_calls = 0
        cache_hits = 0
        for stay in stays:
            if mock or not self.settings.has_serpapi_key:
                continue
            if not force_refresh and self.flights_provider.has_cached(
                origin=norm_origin,
                arrival_id=eff_arrival,
                outbound_date=stay.checkin,
                return_date=stay.checkout,
                adults=adults,
                nonstop_only=nonstop_only,
                max_stops=max_stops,
                outbound_times=outbound_times,
                return_times=return_times,
                deep_search=deep_search,
            ):
                cache_hits += 1
            else:
                planned_calls += 1

        report = FlightSearchReport(
            city=city.lower(),
            origin=norm_origin,
            destination=eff_arrival,
            adults=adults,
            nonstop_only=nonstop_only,
            jpy_to_krw_rate=fx_rate,
            dry_run=dry_run,
            serpapi_calls_planned=planned_calls,
            serpapi_cache_hits=cache_hits,
        )

        if not self.settings.has_serpapi_key and not mock:
            report.notes.append(
                "SERPAPI_API_KEY가 미설정되어 실시간 가격 대신 4대 항공권 플랫폼 딥링크만 생성합니다."
            )

        if dry_run:
            for stay in stays:
                links = build_flight_deeplinks(
                    origin=norm_origin,
                    city=city,
                    outbound_date=stay.checkin,
                    return_date=stay.checkout,
                    adults=adults,
                    nonstop_only=nonstop_only,
                    arrival_id=eff_arrival,
                    outbound_times=outbound_times,
                    return_times=return_times,
                )
                report.windows.append(
                    FlightWindowResult(
                        outbound_date=stay.checkin,
                        return_date=stay.checkout,
                        nights=stay.nights,
                        origin=norm_origin,
                        destination=eff_arrival,
                        status="dry_run",
                        deeplinks=links,
                    )
                )
            report.notes.append(
                f"dry_run 확인: 총 {len(stays)}개 날짜 구간 중 SerpApi 신규 호출 {planned_calls}회 예정 (캐시 히트 {cache_hits}회)."
            )
            return report

        calls_made = 0
        async with httpx.AsyncClient(timeout=25.0) as shared_client:
            for stay in stays:
                try:
                    win_res, live_called = await self.flights_provider.search_window(
                        city=city,
                        origin=norm_origin,
                        outbound_date=stay.checkin,
                        return_date=stay.checkout,
                        adults=adults,
                        nonstop_only=nonstop_only,
                        max_stops=max_stops,
                        outbound_times=outbound_times,
                        return_times=return_times,
                        arrival_id=eff_arrival,
                        jpy_to_krw_rate=fx_rate,
                        force_refresh=force_refresh,
                        mock=mock,
                        max_price_krw=max_price_krw,
                        max_offers=max_offers_per_window,
                        deep_search=deep_search,
                        http_client=(
                            None if self.flights_provider._client is not None else shared_client
                        ),
                    )
                    if live_called:
                        calls_made += 1
                    report.windows.append(win_res)
                except Exception as exc:  # noqa: BLE001
                    report.windows.append(
                        FlightWindowResult(
                            outbound_date=stay.checkin,
                            return_date=stay.checkout,
                            nights=stay.nights,
                            origin=norm_origin,
                            destination=eff_arrival,
                            status="error",
                            error_message=str(exc),
                            deeplinks=build_flight_deeplinks(
                                origin=norm_origin,
                                city=city,
                                outbound_date=stay.checkin,
                                return_date=stay.checkout,
                                adults=adults,
                                nonstop_only=nonstop_only,
                                arrival_id=eff_arrival,
                                outbound_times=outbound_times,
                                return_times=return_times,
                            ),
                        )
                    )

        report.serpapi_calls_made = calls_made
        # Sort windows by cheapest flight first (None at bottom)
        report.windows.sort(
            key=lambda w: (
                w.lowest_price_krw if w.lowest_price_krw is not None else 10**12,
                w.outbound_date,
            )
        )
        return report

    async def compare_trip_windows(
        self,
        *,
        city: str = "tokyo",
        origin: str = "ICN",
        arrival_id: str | None = None,
        priority_hubs: list[str] | None = None,
        range_start: date,
        range_end: date,
        nights: int,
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
    ) -> TripComparisonReport:
        """Compare combined Flight (round-trip) + Stay (N nights) totals across sliding date windows."""
        window_spec = DateWindowSpec(
            range_start=range_start,
            range_end=range_end,
            nights=nights,
            smart_top_k_windows=None,
        )
        all_stays = window_spec.iter_stays()
        stays = all_stays[: max(1, min(max_windows, 10))]
        norm_origin = normalize_origin_code(origin)
        arr_meta = resolve_arrival_meta(city, arrival_id)
        eff_arrival = arr_meta["arrival_id"]
        fx_rate = await self._resolve_fx_rate(
            use_live_fx=use_live_fx, mock=mock, force_refresh=force_refresh
        )

        # Build matching SearchQuery covering the exact evaluated windows
        stay_query = SearchQuery(
            date_window=DateWindowSpec(
                range_start=stays[0].checkin,
                range_end=stays[-1].checkout,
                nights=nights,
                smart_top_k_windows=len(stays),
            ),
            location=LocationFilter(
                city=city.lower(),
                priority_hubs=priority_hubs or [],
            ),
            room=RoomFilter(
                adults=adults,
                min_rating=min_rating,
                max_per_night_krw=max_stay_per_night_krw,
                max_total_krw=max_stay_total_krw,
                exclude_guesthouses=exclude_guesthouses,
            ),
            mode=ExecutionMode.PUBLIC_API,
            jpy_to_krw_rate=fx_rate,
            use_live_fx=use_live_fx,
            dry_run=dry_run,
            force_refresh=force_refresh,
            mock=mock,
        )

        # 1. Quota estimation (flights + stays), reusing saved one-way matrix cache when possible
        matrix_matches: dict[str, dict[str, Any]] = {}
        if not force_refresh and not mock:
            matrix_matches = self._lookup_matrix_window_flights(
                origin=norm_origin,
                destination=eff_arrival,
                adults=adults,
                nonstop_only=nonstop_only,
                outbound_times=outbound_times,
                return_times=return_times,
                max_flight_price_krw=max_flight_price_krw,
                stays=stays,
            )

        flight_calls_needed = 0
        flight_cache_hits = 0
        for st in stays:
            if mock:
                continue
            if st.checkin.isoformat() in matrix_matches:
                flight_cache_hits += 1
                continue
            if not self.settings.has_serpapi_key:
                continue
            if not force_refresh and self.flights_provider.has_cached(
                origin=norm_origin,
                arrival_id=eff_arrival,
                outbound_date=st.checkin,
                return_date=st.checkout,
                adults=adults,
                nonstop_only=nonstop_only,
                max_stops=max_stops,
                outbound_times=outbound_times,
                return_times=return_times,
            ):
                flight_cache_hits += 1
            else:
                flight_calls_needed += 1

        hotel_calls_needed = 0
        hotel_cache_hits = 0
        if include_stays and self.stay_service is not None and not mock:
            stay_est = self.stay_service.estimate_dry_run(stay_query)
            hotel_calls_needed = stay_est.serpapi_calls_needed
            hotel_cache_hits = stay_est.serpapi_cache_hits

        report = TripComparisonReport(
            city=city.lower(),
            origin=norm_origin,
            destination=eff_arrival,
            range_start=range_start,
            range_end=range_end,
            nights=nights,
            adults=adults,
            nonstop_only=nonstop_only,
            jpy_to_krw_rate=fx_rate,
            dry_run=dry_run,
            total_windows=len(stays),
            flight_serpapi_calls_needed=flight_calls_needed,
            flight_cache_hits=flight_cache_hits,
            hotel_serpapi_calls_needed=hotel_calls_needed,
            hotel_cache_hits=hotel_cache_hits,
            total_serpapi_calls_needed=flight_calls_needed + hotel_calls_needed,
        )

        if len(all_stays) > len(stays):
            report.notes.append(
                f"API 쿼터 보호를 위해 전체 {len(all_stays)}개 구간 중 앞 {len(stays)}개 구간만 비교합니다 (max_windows={max_windows})."
            )

        # Precompute calendar scores and deeplinks for every window
        summaries_by_checkin: dict[str, TripWindowSummary] = {}
        for st in stays:
            holidays, peak_nights, surge_score = score_stay_calendar_surge(
                st.checkin, st.checkout
            )
            f_links = build_flight_deeplinks(
                origin=norm_origin,
                city=city,
                outbound_date=st.checkin,
                return_date=st.checkout,
                adults=adults,
                nonstop_only=nonstop_only,
                arrival_id=eff_arrival,
                outbound_times=outbound_times,
                return_times=return_times,
            )
            stay_links_dict: dict[str, str] = {}
            if self.stay_service is not None:
                for dl in self.stay_service.get_filtered_deeplinks(stay_query, [st]):
                    stay_links_dict[dl.provider.value] = dl.url

            summaries_by_checkin[st.checkin.isoformat()] = TripWindowSummary(
                checkin=st.checkin,
                checkout=st.checkout,
                nights=st.nights,
                holiday_names=holidays,
                weekend_or_holiday_nights=peak_nights,
                calendar_surge_score=surge_score,
                flight_deeplinks=f_links,
                stay_deeplink_urls=stay_links_dict,
            )

        if matrix_matches:
            report.notes.append("저장된 편도 항공권 매트릭스 캐시를 재사용했습니다.")

        if dry_run:
            report.windows = list(summaries_by_checkin.values())
            report.notes.append(
                f"dry_run 확인: 총 {len(stays)}개 날짜 구간 비교 시 SerpApi 신규 호출 {report.total_serpapi_calls_needed}회 예정 "
                f"(항공 {flight_calls_needed}회 + 숙소 {hotel_calls_needed}회 / 캐시 히트 항공 {flight_cache_hits}회, 숙소 {hotel_cache_hits}회)."
            )
            return report

        # 2. Execute live/mock flight search per window (reuse matrix cache & single AsyncClient)
        calls_made = 0
        async with httpx.AsyncClient(timeout=25.0) as shared_client:
            for st in stays:
                ci_key = st.checkin.isoformat()
                win_summary = summaries_by_checkin[ci_key]
                m_hit = matrix_matches.get(ci_key)
                if m_hit is not None:
                    win_summary.flight_price_krw = m_hit["price_krw"]
                    win_summary.flight_price_jpy = m_hit["price_jpy"]
                    win_summary.flight_airline = m_hit["airline"]
                    win_summary.flight_stops = m_hit["stops"]
                    win_summary.flight_duration_min = m_hit["duration_min"]
                    win_summary.flight_airport = m_hit.get("arr_airport")
                    continue
                try:
                    f_res, live_called = await self.flights_provider.search_window(
                        city=city,
                        origin=norm_origin,
                        outbound_date=st.checkin,
                        return_date=st.checkout,
                        adults=adults,
                        nonstop_only=nonstop_only,
                        max_stops=max_stops,
                        outbound_times=outbound_times,
                        return_times=return_times,
                        arrival_id=eff_arrival,
                        jpy_to_krw_rate=fx_rate,
                        force_refresh=force_refresh,
                        mock=mock,
                        max_price_krw=max_flight_price_krw,
                        max_offers=5,
                        http_client=(
                            None if self.flights_provider._client is not None else shared_client
                        ),
                    )
                    if live_called:
                        calls_made += 1
                    win_summary.flight_deeplinks = f_res.deeplinks
                    if f_res.cheapest_offer:
                        co = f_res.cheapest_offer
                        win_summary.flight_price_krw = co.price_krw
                        win_summary.flight_price_jpy = co.price_jpy
                        win_summary.flight_airline = ", ".join(co.airlines) if co.airlines else None
                        win_summary.flight_stops = co.stops
                        win_summary.flight_duration_min = co.total_duration_min
                        if co.legs and co.legs[0].arrival_airport_id:
                            win_summary.flight_airport = co.legs[0].arrival_airport_id
                    elif f_res.lowest_price_krw is not None:
                        win_summary.flight_price_krw = f_res.lowest_price_krw
                        win_summary.flight_price_jpy = f_res.lowest_price_jpy
                    if f_res.price_insights:
                        win_summary.flight_price_level = f_res.price_insights.price_level
                except Exception as exc:  # noqa: BLE001
                    report.notes.append(f"[{st.checkin}] 항공권 조회 오류: {exc}")

        # 3. Execute stay search across all compared windows (single batch call to StayFinderService)
        if include_stays and self.stay_service is not None:
            serp_prov = getattr(self.stay_service, "serpapi_provider", None)
            before_hotel_calls = int(getattr(serp_prov, "live_http_calls", 0) or 0)
            stay_report = await self.stay_service.search_stays(
                stay_query.model_copy(update={"dry_run": False})
            )
            after_hotel_calls = int(getattr(serp_prov, "live_http_calls", 0) or 0)
            if not mock and self.settings.has_serpapi_key:
                # Use exact observed live HTTP call delta instead of blind pre-run estimate
                calls_made += max(0, after_hotel_calls - before_hotel_calls)

            # Group confirmed & unknown stays by checkin
            confirmed_by_ci: dict[str, list[Any]] = {}
            unknown_by_ci: dict[str, list[Any]] = {}
            for rec in stay_report.recommended_stays:
                confirmed_by_ci.setdefault(rec.checkin.isoformat(), []).append(rec)
            for unk in stay_report.review_unknown_bathroom_stays:
                unknown_by_ci.setdefault(unk.checkin.isoformat(), []).append(unk)

            for ci_key, win_summary in summaries_by_checkin.items():
                conf_list = sorted(
                    confirmed_by_ci.get(ci_key, []),
                    key=lambda x: x.best_total_krw,
                )
                unk_list = sorted(
                    unknown_by_ci.get(ci_key, []),
                    key=lambda x: x.best_total_krw,
                )
                win_summary.stay_count_confirmed = len(conf_list)
                win_summary.stay_count_unknown = len(unk_list)

                best_stay = conf_list[0] if conf_list else (unk_list[0] if unk_list else None)
                if best_stay is not None:
                    win_summary.stay_name = best_stay.canonical_name
                    win_summary.stay_platform = best_stay.best_provider.value
                    win_summary.stay_bathroom_status = best_stay.bathroom_status.value
                    win_summary.stay_rating = best_stay.rating
                    win_summary.stay_total_krw = best_stay.best_total_krw
                    win_summary.stay_total_jpy = best_stay.best_total_jpy
                    win_summary.stay_per_night_krw = best_stay.best_per_night_krw
                    stay_area = getattr(best_stay, "area_name", None) or getattr(best_stay, "station_walk_text", None)
                    stay_lat = getattr(best_stay, "lat", None)
                    stay_lng = getattr(best_stay, "lng", None)
                    hub_hint = priority_hubs[0] if priority_hubs else None
                    tr_est = estimate_airport_transit(
                        win_summary.flight_airport or arr_meta["primary_airport"],
                        city,
                        area_name=stay_area or hub_hint,
                        lat=stay_lat,
                        lng=stay_lng,
                        mode="express",
                        jpy_to_krw_rate=fx_rate,
                    )
                    if tr_est is not None:
                        win_summary.flight_airport = win_summary.flight_airport or tr_est.arrival_airport
                        win_summary.airport_transit_rt_krw = tr_est.roundtrip_krw
                        win_summary.airport_transit_min = tr_est.oneway_minutes
                        win_summary.airport_transit_route = f"{tr_est.hub_label_ko}({tr_est.route_label})"

        # 4. Combine Flight + Stay totals & compute deltas
        windows = list(summaries_by_checkin.values())
        for w in windows:
            if w.airport_transit_rt_krw is None and w.flight_price_krw is not None:
                hub_hint = priority_hubs[0] if priority_hubs else None
                tr_est = estimate_airport_transit(
                    w.flight_airport or arr_meta["primary_airport"],
                    city,
                    area_name=hub_hint,
                    mode="express",
                    jpy_to_krw_rate=fx_rate,
                )
                if tr_est is not None:
                    w.flight_airport = w.flight_airport or tr_est.arrival_airport
                    w.airport_transit_rt_krw = tr_est.roundtrip_krw
                    w.airport_transit_min = tr_est.oneway_minutes
                    w.airport_transit_route = f"{tr_est.hub_label_ko}({tr_est.route_label})"

            if w.flight_price_krw is not None and w.stay_total_krw is not None:
                w.combined_total_krw = w.flight_price_krw + w.stay_total_krw
                w.combined_total_jpy = (w.flight_price_jpy or 0) + (w.stay_total_jpy or 0)
            elif w.flight_price_krw is not None and not include_stays:
                w.combined_total_krw = w.flight_price_krw
                w.combined_total_jpy = w.flight_price_jpy

            if w.combined_total_krw is not None:
                w.true_trip_total_krw = w.combined_total_krw + (w.airport_transit_rt_krw or 0)

        true_vals = [
            (w.true_trip_total_krw if w.true_trip_total_krw is not None else w.combined_total_krw)
            for w in windows
            if (w.true_trip_total_krw is not None or w.combined_total_krw is not None)
        ]
        min_true = min(true_vals) if true_vals else None
        for w in windows:
            val = w.true_trip_total_krw if w.true_trip_total_krw is not None else w.combined_total_krw
            if val is not None and min_true is not None:
                w.delta_from_cheapest_krw = val - min_true

        # Note when confirmed_private and unknown bathroom stays are mixed across windows
        bath_statuses_used = {
            w.stay_bathroom_status for w in windows if w.stay_bathroom_status
        }
        if "confirmed_private" in bath_statuses_used and "unknown" in bath_statuses_used:
            report.notes.append(
                "주의: 일부 구간은 전용욕실 미확정(unknown) 숙소가 최저가로 포함되었습니다. 비교 시 stay_bathroom을 확인하세요."
            )

        # Sort by true door-to-door total (Flight + Stay + Airport Transit), preferring confirmed_private
        windows.sort(
            key=lambda w: (
                0 if (not include_stays or w.stay_bathroom_status == "confirmed_private") else 1,
                w.true_trip_total_krw
                if w.true_trip_total_krw is not None
                else (w.combined_total_krw if w.combined_total_krw is not None else 10**12),
                w.flight_price_krw if w.flight_price_krw is not None else 10**12,
                w.calendar_surge_score,
                w.checkin,
            )
        )

        report.serpapi_calls_made = calls_made
        report.windows = windows
        if windows:
            best = windows[0]
            report.best_window_label = (
                f"{best.checkin.isoformat()} ~ {best.checkout.isoformat()} ({best.nights}박)"
            )
        return report
