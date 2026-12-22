"""Core StaySearchService orchestrating Stage 1 & Stage 2 pipelines independently of CLI/MCP/Web."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Protocol

from core.cache.price_history import PriceHistoryStore
from core.cache.sqlite_cache import SQLiteCache
from core.config import AppSettings, get_settings
from core.enrichers.overpass import OverpassEnricher
from core.enrichers.transit import build_baseline_nearby_summary
from core.models.offer import BathroomStatus, PlatformOffer
from core.models.query import DateStay, ExecutionMode, PlatformId, SearchQuery
from core.models.result import (
    DryRunEstimate,
    MergedStay,
    NearbySummary,
    PlatformDeeplink,
    ProviderExecutionStatus,
    SearchReport,
    WindowQuote,
)
from core.pipeline.dedup import merge_offers_into_stays, sort_merged_stays
from core.pipeline.window_selector import evaluate_sliding_windows
from core.pricing.fx_rate import fetch_live_jpy_to_krw_rate
from core.providers.base import BaseProvider
from core.providers.deeplinks import build_all_platform_deeplinks
from core.providers.mock_provider import MockProvider
from core.providers.rakuten import RakutenProvider
from core.providers.serpapi_hotels import SerpApiHotelsProvider


class SpatialEnricherProtocol(Protocol):
    async def enrich_offer_nearby(
        self,
        offer: PlatformOffer,
        query: SearchQuery,
        base_summary: NearbySummary,
    ) -> NearbySummary: ...


class TopNVerifierProtocol(Protocol):
    async def verify_candidates(
        self,
        candidates: list[MergedStay],
        query: SearchQuery,
    ) -> tuple[list[MergedStay], list[ProviderExecutionStatus]]: ...


class StaySearchService:
    """Transport-agnostic facade for searching, filtering, deduplicating, and verifying stays."""

    def __init__(
        self,
        settings: AppSettings | None = None,
        cache: SQLiteCache | None = None,
        price_history: PriceHistoryStore | None = None,
        rakuten_provider: BaseProvider | None = None,
        serpapi_provider: BaseProvider | None = None,
        airbnb_provider: BaseProvider | None = None,
        spatial_enricher: SpatialEnricherProtocol | None = None,
        ota_verifier: TopNVerifierProtocol | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.cache = cache or SQLiteCache(self.settings.cache_db_path)
        self.price_history = price_history or PriceHistoryStore(self.settings.cache_db_path)
        self.mock_provider = MockProvider()
        self.rakuten_provider = rakuten_provider or RakutenProvider(
            self.settings, self.cache
        )
        self.serpapi_provider = serpapi_provider or SerpApiHotelsProvider(
            self.settings, self.cache
        )
        self.airbnb_provider = airbnb_provider
        self.spatial_enricher = spatial_enricher or OverpassEnricher(
            self.settings, self.cache
        )
        self.ota_verifier = ota_verifier

    def estimate_dry_run(self, query: SearchQuery) -> DryRunEstimate:
        """Estimate external API quota consumption and cache hit savings without network calls."""
        all_stays = query.date_window.iter_stays()
        total_win = len(all_stays)
        top_k = query.date_window.smart_top_k_windows
        selected_win = min(total_win, top_k) if top_k is not None else total_win

        warnings: list[str] = []
        if query.mock:
            return DryRunEstimate(
                total_sliding_windows=total_win,
                selected_windows_count=selected_win,
                rakuten_calls_needed=0,
                rakuten_cache_hits=0,
                serpapi_calls_needed=0,
                serpapi_cache_hits=0,
                overpass_note="Mock 모드: 외부 네트워크 호출 0회",
                browser_actions_planned=0,
                warnings=["--mock 모드가 활성화되어 모든 데이터가 로컬 픽스처에서 조회됩니다."],
            )

        # Inspect Rakuten cache hits across all sliding windows
        rak_hits = 0
        rak_needed = 0
        if self.settings.has_rakuten_key and self.rakuten_provider is not None:
            cache_key_fn = getattr(self.rakuten_provider, "cache_key_for", None)
            for stay in all_stays:
                if not query.force_refresh and callable(cache_key_fn):
                    key = cache_key_fn(query, stay)
                    if self.cache.has_valid(key):
                        rak_hits += 1
                        continue
                rak_needed += 1
        else:
            warnings.append(
                "RAKUTEN_APP_ID 미설정: 라쿠텐 트래블 조회가 생략되며 공휴일 달력 기준으로만 스마트 윈도우를 선정합니다."
            )

        # Inspect SerpApi cache hits across selected windows
        # Note: prior to running Rakuten, we check calendar-ranked candidate windows for cache hit estimate
        window_quotes, candidate_stays = evaluate_sliding_windows(query)
        serp_hits = 0
        serp_needed = 0
        if self.settings.has_serpapi_key and self.serpapi_provider is not None:
            cache_key_fn = getattr(self.serpapi_provider, "cache_key_for", None)
            for stay in candidate_stays:
                if not query.force_refresh and callable(cache_key_fn):
                    key = cache_key_fn(query, stay)
                    if self.cache.has_valid(key):
                        serp_hits += 1
                        continue
                serp_needed += 1
        else:
            warnings.append(
                "SERPAPI_API_KEY 미설정: Booking.com / Agoda / Hotels.com API 조회가 생략되고 조건 검색 딥링크만 생성됩니다."
            )

        browser_planned = 0
        if query.mode == ExecutionMode.LOCAL_PERSONAL:
            browser_planned = selected_win + query.verify_top_n
        elif query.verify_top_n > 0:
            warnings.append(
                "현재 public_api 모드이므로 에어비앤비 브라우저 조회 및 로그인 회원가 검증은 실행되지 않습니다."
            )

        # Stage 1C caps detail breakdowns globally at `query.detail_top_n` across all windows.
        serp_detail_planned = 0
        if (
            self.settings.has_serpapi_key
            and self.serpapi_provider is not None
            and query.detail_top_n > 0
        ):
            serp_detail_planned = query.detail_top_n

        return DryRunEstimate(
            total_sliding_windows=total_win,
            selected_windows_count=selected_win,
            rakuten_calls_needed=rak_needed,
            rakuten_cache_hits=rak_hits,
            serpapi_calls_needed=serp_needed,
            serpapi_cache_hits=serp_hits,
            serpapi_detail_calls_planned=serp_detail_planned,
            overpass_note="고유 좌표 격자(약 25m 단위)당 1회 무료 조회 후 SQLite 30일 캐시 재사용",
            browser_actions_planned=browser_planned,
            warnings=warnings,
        )

    def get_filtered_deeplinks(
        self,
        query: SearchQuery,
        stays: list[DateStay] | None = None,
    ) -> list[PlatformDeeplink]:
        target_stays = stays if stays is not None else query.date_window.iter_stays()
        return build_all_platform_deeplinks(query, target_stays)

    async def recommend_cheapest_dates(self, query: SearchQuery) -> list[WindowQuote]:
        """Rank all sliding windows in query.date_window using JP holiday calendar + free Rakuten/Mock baseline."""
        all_stays = query.date_window.iter_stays()
        baseline_by_checkin: dict[str, list[PlatformOffer]] = {}

        if query.mock:
            for stay in all_stays:
                offers = await self.mock_provider.search(query, stay)
                baseline_by_checkin[stay.checkin.isoformat()] = [
                    o for o in offers if o.provider == PlatformId.RAKUTEN
                ]
        elif self.rakuten_provider is not None and self.settings.has_rakuten_key:
            for stay in all_stays:
                offers = await self.rakuten_provider.search(query, stay)
                baseline_by_checkin[stay.checkin.isoformat()] = offers

        quotes, _ = evaluate_sliding_windows(query, baseline_by_checkin)
        return quotes

    async def search_stays(self, query: SearchQuery) -> SearchReport:
        """Execute full 2-stage search, classification, Overpass enrichment, and cross-platform deduplication."""
        now = datetime.now(timezone.utc)
        if not query.mock and query.use_live_fx:
            live_rate, _fx_src = await fetch_live_jpy_to_krw_rate(
                self.cache,
                fallback_rate=query.jpy_to_krw_rate,
                force_refresh=query.force_refresh,
            )
            query = query.model_copy(update={"jpy_to_krw_rate": live_rate})

        dry_estimate = self.estimate_dry_run(query)
        if query.dry_run:
            quotes, selected_stays = evaluate_sliding_windows(query)
            return SearchReport(
                query=query,
                generated_at=now,
                dry_run_estimate=dry_estimate,
                windows=quotes,
                deeplinks=self.get_filtered_deeplinks(query, selected_stays),
            )

        all_stays = query.date_window.iter_stays()
        provider_statuses: list[ProviderExecutionStatus] = []
        raw_offers: list[PlatformOffer] = []
        rakuten_by_checkin: dict[str, list[PlatformOffer]] = {}

        # ---------------- STAGE 1A: Baseline Scan (Mock or Rakuten across all windows) ----------------
        if query.mock:
            for stay in all_stays:
                m_offers = await self.mock_provider.search(query, stay)
                rakuten_by_checkin[stay.checkin.isoformat()] = [
                    o for o in m_offers if o.provider == PlatformId.RAKUTEN
                ]
            window_quotes, selected_stays = evaluate_sliding_windows(query, rakuten_by_checkin)
            for stay in selected_stays:
                m_offers = await self.mock_provider.search(query, stay)
                if query.mode == ExecutionMode.LOCAL_PERSONAL and query.verify_top_n > 0:
                    m_offers = [
                        self.mock_provider.apply_mock_member_discount(o, query, stay)
                        for o in m_offers
                    ]
                raw_offers.extend(m_offers)
            provider_statuses.append(
                ProviderExecutionStatus(
                    provider="mock",
                    status="ok",
                    offers_count=len(raw_offers),
                    message="결정론적 로컬 Mock 카탈로그 조회 완료",
                )
            )
        else:
            # Real Stage 1A: Free Rakuten Travel API across all windows for smart date selection
            if self.rakuten_provider is not None and self.settings.has_rakuten_key:
                rak_total = 0
                rak_errors: list[str] = []
                for stay in all_stays:
                    try:
                        r_offers = await self.rakuten_provider.search(query, stay)
                        rakuten_by_checkin[stay.checkin.isoformat()] = r_offers
                        rak_total += len(r_offers)
                    except Exception as exc:  # noqa: BLE001
                        rak_errors.append(f"{stay.checkin}: {exc}")
                window_quotes, selected_stays = evaluate_sliding_windows(
                    query, rakuten_by_checkin
                )
                for stay in selected_stays:
                    raw_offers.extend(rakuten_by_checkin.get(stay.checkin.isoformat(), []))
                provider_statuses.append(
                    ProviderExecutionStatus(
                        provider="rakuten",
                        status="error" if (rak_errors and rak_total == 0) else "ok",
                        offers_count=rak_total,
                        message="; ".join(rak_errors) if rak_errors else None,
                    )
                )
            else:
                window_quotes, selected_stays = evaluate_sliding_windows(query)
                provider_statuses.append(
                    ProviderExecutionStatus(
                        provider="rakuten",
                        status="skipped",
                        offers_count=0,
                        message="RAKUTEN_APP_ID 미설정",
                    )
                )

            # Real Stage 1B: SerpApi Google Hotels ONLY on selected Top-K cheapest windows
            if self.serpapi_provider is not None and self.settings.has_serpapi_key:
                serp_count = 0
                all_cached = True
                serp_errors: list[str] = []
                for stay in selected_stays:
                    try:
                        s_offers = await self.serpapi_provider.search(query, stay)
                        if any(not o.from_cache for o in s_offers):
                            all_cached = False
                        serp_count += len(s_offers)
                        raw_offers.extend(s_offers)
                    except Exception as exc:  # noqa: BLE001
                        all_cached = False
                        serp_errors.append(f"{stay.checkin}: {exc}")
                provider_statuses.append(
                    ProviderExecutionStatus(
                        provider="serpapi_google_hotels",
                        status="error"
                        if (serp_errors and serp_count == 0)
                        else ("cached" if (serp_count > 0 and all_cached) else "ok"),
                        offers_count=serp_count,
                        message="; ".join(serp_errors) if serp_errors else None,
                    )
                )
            else:
                provider_statuses.append(
                    ProviderExecutionStatus(
                        provider="serpapi_google_hotels",
                        status="skipped",
                        offers_count=0,
                        message="SERPAPI_API_KEY 미설정",
                    )
                )

            # ---------------- STAGE 2A: Airbnb Local Browser Search (local_personal mode ONLY) ----------------
            if query.mode == ExecutionMode.LOCAL_PERSONAL and self.airbnb_provider is not None:
                profile_mgr = getattr(self.airbnb_provider, "profile_manager", None)
                if profile_mgr is not None and not profile_mgr.is_profile_initialized("airbnb"):
                    provider_statuses.append(
                        ProviderExecutionStatus(
                            provider="airbnb_browser",
                            status="skipped",
                            offers_count=0,
                            message="Airbnb 로컬 Chrome 프로필이 미설정 상태입니다. `stayfinder auth login --provider airbnb`로 먼저 로그인해 주세요.",
                        )
                    )
                else:
                    abnb_count = 0
                    for stay in selected_stays:
                        try:
                            a_offers = await self.airbnb_provider.search(query, stay)
                            abnb_count += len(a_offers)
                            raw_offers.extend(a_offers)
                        except Exception as exc:  # noqa: BLE001
                            status_kind = (
                                "paused_challenge"
                                if exc.__class__.__name__ == "ChallengeDetectedError"
                                else "error"
                            )
                            provider_statuses.append(
                                ProviderExecutionStatus(
                                    provider="airbnb_browser",
                                    status=status_kind,  # type: ignore[arg-type]
                                    offers_count=abnb_count,
                                    message=str(exc),
                                )
                            )
                            break
                    else:
                        provider_statuses.append(
                            ProviderExecutionStatus(
                                provider="airbnb_browser",
                                status="ok",
                                offers_count=abnb_count,
                            )
                        )

        # ---------------- FILTERING: Private Room, Bathroom, Rating & Budget ----------------
        excluded_shared_count = 0
        excluded_budget_or_rating_count = 0
        candidate_offers: list[PlatformOffer] = []

        def _offer_passes_filters(off: PlatformOffer) -> tuple[bool, str | None]:
            if query.room.private_room_only and not off.is_private_room:
                return False, "shared"
            if (
                query.room.private_bathroom_only
                and off.bathroom_status == BathroomStatus.SHARED_EXCLUDED
            ):
                return False, "shared"
            if (
                query.room.min_room_sqm is not None
                and off.room_sqm is not None
                and off.room_sqm < query.room.min_room_sqm
            ):
                return False, "budget_or_rating"
            if query.room.min_rating is not None:
                if off.rating is None or off.rating < query.room.min_rating:
                    return False, "budget_or_rating"
            if (
                query.room.max_per_night_jpy is not None
                and off.price.per_night_jpy > query.room.max_per_night_jpy
            ):
                return False, "budget_or_rating"
            if (
                query.room.max_per_night_krw is not None
                and off.price.per_night_krw > query.room.max_per_night_krw
            ):
                return False, "budget_or_rating"
            if (
                query.room.max_total_jpy is not None
                and off.price.total_price_jpy > query.room.max_total_jpy
            ):
                return False, "budget_or_rating"
            if (
                query.room.max_total_krw is not None
                and off.price.total_price_krw > query.room.max_total_krw
            ):
                return False, "budget_or_rating"
            return True, None

        for off in raw_offers:
            passed, reason = _offer_passes_filters(off)
            if not passed:
                if reason == "shared":
                    excluded_shared_count += 1
                else:
                    excluded_budget_or_rating_count += 1
                continue
            candidate_offers.append(off)

        # ---------------- STAGE 1C: SerpApi property_token Top-N OTA Breakdown ----------------
        fetch_detail_fn = getattr(self.serpapi_provider, "fetch_property_details", None)
        if (
            not query.mock
            and query.detail_top_n > 0
            and self.settings.has_serpapi_key
            and callable(fetch_detail_fn)
        ):
            # Pick top N cheapest distinct (property_token, checkin) candidates that passed initial filters
            token_candidates: list[PlatformOffer] = []
            seen_tok_keys: set[tuple[str, str]] = set()
            for off in sorted(candidate_offers, key=lambda o: o.price.total_price_jpy):
                if not off.property_token:
                    continue
                tk = (off.property_token, off.checkin.isoformat())
                if tk in seen_tok_keys:
                    continue
                seen_tok_keys.add(tk)
                token_candidates.append(off)
                if len(token_candidates) >= query.detail_top_n:
                    break

            detail_offers_added = 0
            detail_errors: list[str] = []
            detail_all_cached = True
            replaced_tokens: set[tuple[str, str]] = set()
            expanded_offers: list[PlatformOffer] = []

            for base_off in token_candidates:
                assert base_off.property_token is not None
                stay_obj = DateStay(
                    checkin=base_off.checkin,
                    checkout=base_off.checkout,
                    nights=base_off.nights,
                )
                try:
                    d_offers = await fetch_detail_fn(
                        base_off.property_token,
                        query,
                        stay_obj,
                        fallback_name=base_off.raw_name,
                        fallback_lat=base_off.lat,
                        fallback_lon=base_off.lon,
                        fallback_rating=base_off.rating,
                        fallback_station_text=base_off.station_walk_text,
                    )
                    if d_offers:
                        if any(not o.from_cache for o in d_offers):
                            detail_all_cached = False
                        # Always replace the generic list-level google_hotels offer once detail breakdown
                        # succeeded — even if all detail rooms turned out to be dormitories/shared bath!
                        replaced_tokens.add(
                            (base_off.property_token, base_off.checkin.isoformat())
                        )
                        for d_off in d_offers:
                            passed_d, reason_d = _offer_passes_filters(d_off)
                            if passed_d:
                                expanded_offers.append(d_off)
                                detail_offers_added += 1
                            elif reason_d == "shared":
                                excluded_shared_count += 1
                            else:
                                excluded_budget_or_rating_count += 1
                except Exception as exc:  # noqa: BLE001
                    detail_all_cached = False
                    detail_errors.append(f"{base_off.raw_name}: {exc}")

            if replaced_tokens:
                candidate_offers = [
                    o
                    for o in candidate_offers
                    if not (
                        o.provider == PlatformId.GOOGLE_HOTELS
                        and o.property_token
                        and (o.property_token, o.checkin.isoformat()) in replaced_tokens
                    )
                ]
                candidate_offers.extend(expanded_offers)

            if token_candidates:
                provider_statuses.append(
                    ProviderExecutionStatus(
                        provider="serpapi_property_details",
                        status="error"
                        if (detail_errors and detail_offers_added == 0)
                        else ("cached" if (detail_offers_added > 0 and detail_all_cached) else "ok"),
                        offers_count=detail_offers_added,
                        message="; ".join(detail_errors)
                        if detail_errors
                        else f"상위 {len(token_candidates)}개 숙소 OTA별 가격 분해 완료",
                    )
                )

        # ---------------- SPATIAL ENRICHMENT: Transit + OSM Overpass ----------------
        nearby_by_key: dict[str, NearbySummary] = {}
        location_passed_offers: list[PlatformOffer] = []
        excluded_location_count = 0

        for off in candidate_offers:
            o_key = f"{off.provider.value}:{off.external_id}:{off.checkin.isoformat()}"
            base_nearby = build_baseline_nearby_summary(off, query.location)
            if query.mock:
                enriched = self.mock_provider.get_mock_nearby(off, query, base_nearby)
            elif self.spatial_enricher is not None:
                enriched = await self.spatial_enricher.enrich_offer_nearby(
                    off, query, base_nearby
                )
            else:
                enriched = base_nearby

            if not enriched.meets_station_criteria or (
                query.location.require_convenience_or_mart
                and not enriched.meets_convenience_criteria
            ):
                excluded_location_count += 1
                continue

            nearby_by_key[o_key] = enriched
            location_passed_offers.append(off)

        # ---------------- DEDUPLICATION & CROSS-PLATFORM MERGING ----------------
        all_merged = merge_offers_into_stays(location_passed_offers, nearby_by_key, query)

        confirmed_stays = [
            s for s in all_merged if s.bathroom_status == BathroomStatus.CONFIRMED_PRIVATE
        ]
        unknown_stays = (
            [s for s in all_merged if s.bathroom_status == BathroomStatus.UNKNOWN]
            if query.room.include_unknown_bathroom_in_review
            else []
        )

        # ---------------- STAGE 2B: Top-N Logged-in OTA Price Verification ----------------
        if (
            not query.mock
            and query.mode == ExecutionMode.LOCAL_PERSONAL
            and query.verify_top_n > 0
            and self.ota_verifier is not None
            and confirmed_stays
        ):
            confirmed_stays, verify_statuses = await self.ota_verifier.verify_candidates(
                confirmed_stays, query
            )
            confirmed_stays = sort_merged_stays(
                confirmed_stays, query.sort_by, query.location
            )
            provider_statuses.extend(verify_statuses)

        # ---------------- PRICE HISTORY SNAPSHOT & DELTA ----------------
        if not query.mock and self.price_history is not None:
            if confirmed_stays:
                confirmed_stays = self.price_history.annotate_and_record(
                    query.location.city, confirmed_stays, recorded_at=now
                )
            if unknown_stays:
                unknown_stays = self.price_history.annotate_and_record(
                    query.location.city, unknown_stays, recorded_at=now
                )

        # Update WindowQuote summaries with actual best merged prices
        for wq in window_quotes:
            win_stays = [
                s
                for s in confirmed_stays
                if s.checkin == wq.checkin and s.checkout == wq.checkout
            ]
            wq.candidate_count = len(win_stays)
            if win_stays:
                top_stay = win_stays[0]
                wq.best_merged_total_jpy = top_stay.best_total_jpy
                wq.best_merged_total_krw = top_stay.best_total_krw
                wq.best_stay_name = top_stay.canonical_name
                wq.best_provider = top_stay.best_provider

        deeplinks = self.get_filtered_deeplinks(query, selected_stays)

        return SearchReport(
            query=query,
            generated_at=now,
            dry_run_estimate=dry_estimate,
            windows=window_quotes,
            recommended_stays=confirmed_stays,
            review_unknown_bathroom_stays=unknown_stays,
            excluded_shared_count=excluded_shared_count,
            excluded_location_count=excluded_location_count,
            excluded_budget_or_rating_count=excluded_budget_or_rating_count,
            deeplinks=deeplinks,
            provider_statuses=provider_statuses,
        )

    async def verify_top_candidates_logged_in(
        self,
        candidates: list[MergedStay],
        query: SearchQuery,
    ) -> tuple[list[MergedStay], list[ProviderExecutionStatus]]:
        """Explicitly run Stage 2 logged-in price verification on given candidates."""
        if query.mode != ExecutionMode.LOCAL_PERSONAL:
            return candidates, [
                ProviderExecutionStatus(
                    provider="ota_login_verifier",
                    status="skipped",
                    offers_count=0,
                    message="local_personal 모드에서만 내 계정 브라우저 회원가 재확인이 허용됩니다.",
                )
            ]

        if query.mock:
            updated: list[MergedStay] = []
            for idx, stay_item in enumerate(candidates):
                if idx >= max(1, query.verify_top_n):
                    updated.append(stay_item)
                    continue
                stay_interval = DateStay(
                    checkin=stay_item.checkin,
                    checkout=stay_item.checkout,
                    nights=stay_item.nights,
                )
                new_offers = sorted(
                    [
                        self.mock_provider.apply_mock_member_discount(o, query, stay_interval)
                        for o in stay_item.offers
                    ],
                    key=lambda o: o.price.total_price_jpy,
                )
                best = new_offers[0]
                worst = new_offers[-1]
                updated.append(
                    stay_item.model_copy(
                        update={
                            "offers": new_offers,
                            "best_provider": best.provider,
                            "best_total_jpy": best.price.total_price_jpy,
                            "best_total_krw": best.price.total_price_krw,
                            "best_per_night_jpy": best.price.per_night_jpy,
                            "best_per_night_krw": best.price.per_night_krw,
                            "best_deeplink_url": best.deeplink_url,
                            "max_platform_spread_jpy": max(
                                0, worst.price.total_price_jpy - best.price.total_price_jpy
                            ),
                        }
                    )
                )
            return sort_merged_stays(updated, query.sort_by, query.location), [
                ProviderExecutionStatus(
                    provider="ota_login_verifier",
                    status="ok",
                    offers_count=min(len(candidates), query.verify_top_n),
                    message="Mock 로그인 회원가 할인 적용 완료",
                )
            ]

        if self.ota_verifier is None:
            return candidates, [
                ProviderExecutionStatus(
                    provider="ota_login_verifier",
                    status="skipped",
                    offers_count=0,
                    message="OTA 브라우저 검증기가 초기화되지 않았습니다.",
                )
            ]
        return await self.ota_verifier.verify_candidates(candidates, query)
