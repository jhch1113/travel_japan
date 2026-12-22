"""One-way split flight matrix builder, JSON persistence, price-diff tracker & 0-call local combiner.

Why this exists:
- Searching every `(outbound_date, return_date)` round-trip pair across `[range_start, range_end]`
  with `min_nights` requires `O(M * N)` API calls (e.g., 10 calls for 01-03..01-11 min 5N).
- Splitting into one-way legs (`type=2`) requires only `O(M + N)` calls (4 outbound + 4 return = 8),
  captures exact outbound AND return flight times/numbers, discovers cross-LCC combinations,
  stores only the user-requested time-window offers in a tiny JSON file, tracks price diffs
  against the previous snapshot, and lets subsequent filtering/queries run locally with 0 API calls.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from core.cache.sqlite_cache import SQLiteCache
from core.config import AppSettings
from core.models.flight import (
    FlightMatrixDaySnapshot,
    FlightMatrixPair,
    FlightMatrixSnapshot,
    UnifiedFlightFare,
)
from core.browser.challenge_guard import ChallengeDetectedError
from core.pricing.airport_transit import (
    estimate_airport_transit,
    extract_airports_from_summary,
)
from core.pricing.baggage import estimate_baggage_addon
from core.pricing.fx_rate import fetch_live_jpy_to_krw_rate
from core.providers.naver_flights_browser import NaverFlightsBrowserProvider
from core.providers.serpapi_flights import (
    SerpApiFlightsProvider,
    normalize_origin_code,
    resolve_arrival_meta,
)


def compute_matrix_dates(
    range_start: date,
    range_end: date,
    min_nights: int,
    max_nights: int | None = None,
) -> tuple[list[date], list[date], int]:
    """Compute exact outbound & return date sets needed for `[range_start, range_end]`.

    Returns `(outbound_dates, return_dates, total_roundtrip_pairs)`.
    """
    span = (range_end - range_start).days
    if span < 1:
        raise ValueError("range_end는 range_start 이후 날짜여야 합니다.")
    if min_nights < 1 or min_nights > span:
        raise ValueError(
            f"min_nights({min_nights})는 1 이상, 전체 기간({span}박) 이하여야 합니다."
        )
    eff_max = min(max_nights, span) if max_nights is not None else span
    if eff_max < min_nights:
        raise ValueError(
            f"max_nights({eff_max})는 min_nights({min_nights}) 이상이어야 합니다."
        )

    outbound_set: set[date] = set()
    return_set: set[date] = set()
    pair_count = 0
    for offset in range(span):
        out_d = range_start + timedelta(days=offset)
        for n in range(min_nights, eff_max + 1):
            ret_d = out_d + timedelta(days=n)
            if ret_d <= range_end:
                outbound_set.add(out_d)
                return_set.add(ret_d)
                pair_count += 1

    return sorted(outbound_set), sorted(return_set), pair_count


def select_hybrid_candidate_windows(
    pairs: list[FlightMatrixPair],
    top_k: int,
    *,
    verify_all: bool = False,
) -> list[tuple[date, date, int]]:
    """Select candidate windows for round-trip verification without duration starvation.

    - If `verify_all=True`: returns all unique `(outbound_date, return_date, nights)` windows.
    - Otherwise: first selects the cheapest window for EACH distinct `nights` count
      (so 5N/6N/7N are all represented), then fills remaining slots up to `top_k` by lowest
      `total_price_krw`.
    """
    if not pairs:
        return []

    seen: set[tuple[date, date, int]] = set()
    unique_pairs: list[FlightMatrixPair] = []
    for p in sorted(pairs, key=lambda x: (x.total_price_krw, -x.nights, x.outbound_date)):
        key = (p.outbound_date, p.return_date, p.nights)
        if key not in seen:
            seen.add(key)
            unique_pairs.append(p)

    if verify_all:
        return [(p.outbound_date, p.return_date, p.nights) for p in unique_pairs]

    eff_k = max(1, top_k)
    chosen: list[tuple[date, date, int]] = []
    chosen_set: set[tuple[date, date, int]] = set()

    # Pass 1: cheapest window per distinct night count (duration-stratified)
    best_by_nights: dict[int, FlightMatrixPair] = {}
    for p in unique_pairs:
        if p.nights not in best_by_nights:
            best_by_nights[p.nights] = p
    for _, p in sorted(best_by_nights.items(), key=lambda kv: (kv[1].total_price_krw, -kv[0])):
        if len(chosen) >= eff_k:
            break
        key = (p.outbound_date, p.return_date, p.nights)
        chosen.append(key)
        chosen_set.add(key)

    # Pass 2: fill remaining slots with overall cheapest windows
    for p in unique_pairs:
        if len(chosen) >= eff_k:
            break
        key = (p.outbound_date, p.return_date, p.nights)
        if key not in chosen_set:
            chosen.append(key)
            chosen_set.add(key)

    return chosen


def build_matrix_id(
    *,
    origin: str,
    destination: str,
    range_start: date,
    range_end: date,
    min_nights: int,
    max_nights: int | None = None,
    outbound_times: str | None = None,
    return_times: str | None = None,
    nonstop_only: bool = True,
    deep_search: bool = False,
) -> str:
    """Create a deterministic, filesystem-safe snapshot identifier."""

    def _slug(val: str) -> str:
        return re.sub(r"[^A-Za-z0-9_-]+", "-", val.strip()).strip("-")

    parts = [
        _slug(origin),
        "to",
        _slug(destination),
        range_start.isoformat(),
        range_end.isoformat(),
        f"min{min_nights}",
    ]
    if max_nights is not None:
        parts.append(f"max{max_nights}")
    if outbound_times:
        parts.append(f"out{_slug(outbound_times)}")
    if return_times:
        parts.append(f"ret{_slug(return_times)}")
    if not nonstop_only:
        parts.append("stops")
    if deep_search:
        parts.append("deep")
    return "_".join(parts)


class FlightMatrixService:
    """Manages one-way flight matrix collection, JSON persistence, price diffs & 0-call queries."""

    def __init__(
        self,
        settings: AppSettings,
        cache: SQLiteCache,
        flights_provider: SerpApiFlightsProvider | None = None,
        matrix_dir: Path | None = None,
    ) -> None:
        self.settings = settings
        self.cache = cache
        self.flights_provider = flights_provider or SerpApiFlightsProvider(settings, cache)
        self.matrix_dir = matrix_dir or (settings.cache_db_path.parent / "flight_matrices")

    def _snapshot_path(self, matrix_id: str) -> Path:
        safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", matrix_id)
        return self.matrix_dir / f"{safe_id}.json"

    def load_matrix(self, matrix_id_or_path: str) -> FlightMatrixSnapshot:
        """Load a saved flight matrix JSON strictly confined to `self.matrix_dir`."""
        base_dir = self.matrix_dir.resolve()
        raw_input = str(matrix_id_or_path or "").strip()
        if not raw_input:
            raise ValueError("matrix_id는 비어 있을 수 없습니다.")

        p = Path(raw_input)
        # Allow direct file path ONLY if it resolves inside `self.matrix_dir`
        if p.is_absolute() or "/" in raw_input or "\\" in raw_input:
            candidate = p.resolve()
            try:
                candidate.relative_to(base_dir)
            except ValueError as exc:
                raise ValueError(
                    f"허용되지 않은 매트릭스 경로입니다(저장 디렉터리 외부 접근 차단): {raw_input}"
                ) from exc
        else:
            candidate = self._snapshot_path(raw_input).resolve()
            try:
                candidate.relative_to(base_dir)
            except ValueError as exc:
                raise ValueError(f"유효하지 않은 matrix_id입니다: {raw_input}") from exc

        if not candidate.exists():
            raise FileNotFoundError(
                f"저장된 항공권 매트릭스 JSON을 찾을 수 없습니다: {matrix_id_or_path}"
            )
        raw = json.loads(candidate.read_text(encoding="utf-8"))
        snap = FlightMatrixSnapshot.model_validate(raw)
        snap.json_path = str(candidate)
        return snap

    def list_matrices(self) -> list[dict[str, Any]]:
        """List locally persisted flight matrix snapshots (most recently updated first)."""
        if not self.matrix_dir.exists():
            return []
        entries: list[dict[str, Any]] = []
        for path in sorted(
            self.matrix_dir.glob("*.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        ):
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                entries.append(
                    {
                        "matrix_id": raw.get("matrix_id", path.stem),
                        "route": f"{raw.get('origin')} -> {raw.get('destination')}",
                        "range": f"{raw.get('range_start')} ~ {raw.get('range_end')}",
                        "min_nights": raw.get("min_nights"),
                        "outbound_times": raw.get("outbound_times"),
                        "return_times": raw.get("return_times"),
                        "updated_at": raw.get("updated_at"),
                        "json_path": str(path),
                    }
                )
            except Exception:  # noqa: BLE001
                continue
        return entries

    def _save_matrix(self, snapshot: FlightMatrixSnapshot) -> Path:
        self.matrix_dir.mkdir(parents=True, exist_ok=True)
        path = self._snapshot_path(snapshot.matrix_id)
        snapshot.json_path = str(path)
        # Atomic write (excludes None to minimize file size & token overhead)
        payload = snapshot.model_dump(mode="json", exclude_none=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.matrix_dir), prefix=f".{path.stem}_", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return path

    async def build_matrix(
        self,
        *,
        city: str = "tokyo",
        origin: str = "ICN,GMP",
        arrival_id: str | None = None,
        range_start: date,
        range_end: date,
        min_nights: int = 5,
        max_nights: int | None = None,
        adults: int = 1,
        nonstop_only: bool = True,
        max_stops: int | None = None,
        outbound_times: str | None = None,
        return_times: str | None = None,
        max_offers_per_day: int = 5,
        use_live_fx: bool = True,
        dry_run: bool = True,
        force_refresh: bool = False,
        mock: bool = False,
        deep_search: bool = False,
        verify_roundtrip_top_k: int = 0,
        verify_all_roundtrip: bool = False,
        include_naver: bool = False,
        naver_provider: NaverFlightsBrowserProvider | None = None,
    ) -> FlightMatrixSnapshot:
        """Build or refresh a one-way split flight matrix JSON for `[range_start, range_end]`."""
        norm_origin = normalize_origin_code(origin)
        arr_meta = resolve_arrival_meta(city, arrival_id)
        eff_dest = arr_meta["arrival_id"]
        out_dates, ret_dates, pair_count = compute_matrix_dates(
            range_start, range_end, min_nights, max_nights
        )

        if use_live_fx and not mock:
            fx_rate, _ = await fetch_live_jpy_to_krw_rate(
                self.cache,
                fallback_rate=self.settings.jpy_to_krw_rate,
                force_refresh=force_refresh,
            )
        else:
            fx_rate = self.settings.jpy_to_krw_rate

        matrix_id = build_matrix_id(
            origin=norm_origin,
            destination=eff_dest,
            range_start=range_start,
            range_end=range_end,
            min_nights=min_nights,
            max_nights=max_nights,
            outbound_times=outbound_times,
            return_times=return_times,
            nonstop_only=nonstop_only,
            deep_search=deep_search,
        )

        # Load prior JSON snapshot (if any) to track price diffs
        prior_snap: FlightMatrixSnapshot | None = None
        prior_path = self._snapshot_path(matrix_id)
        if prior_path.exists():
            try:
                prior_snap = self.load_matrix(str(prior_path))
            except Exception:  # noqa: BLE001
                prior_snap = None

        planned_calls = 0
        cache_hits = 0
        for d in out_dates:
            if mock or not self.settings.has_serpapi_key:
                continue
            if not force_refresh and self.flights_provider.has_cached_oneway(
                origin=norm_origin,
                arrival_id=eff_dest,
                flight_date=d,
                adults=adults,
                nonstop_only=nonstop_only,
                max_stops=max_stops,
                outbound_times=outbound_times,
                deep_search=deep_search,
            ):
                cache_hits += 1
            else:
                planned_calls += 1
        for d in ret_dates:
            if mock or not self.settings.has_serpapi_key:
                continue
            if not force_refresh and self.flights_provider.has_cached_oneway(
                origin=eff_dest,
                arrival_id=norm_origin,
                flight_date=d,
                adults=adults,
                nonstop_only=nonstop_only,
                max_stops=max_stops,
                outbound_times=return_times,
                deep_search=deep_search,
            ):
                cache_hits += 1
            else:
                planned_calls += 1

        rt_planned_upper = 0
        if not mock and self.settings.has_serpapi_key:
            if verify_all_roundtrip:
                for out_d in out_dates:
                    for ret_d in ret_dates:
                        n = (ret_d - out_d).days
                        eff_max_n = min(max_nights, (range_end - range_start).days) if max_nights is not None else (range_end - range_start).days
                        if min_nights <= n <= eff_max_n:
                            if not force_refresh and self.flights_provider.has_cached(
                                origin=norm_origin,
                                arrival_id=eff_dest,
                                outbound_date=out_d,
                                return_date=ret_d,
                                adults=adults,
                                nonstop_only=nonstop_only,
                                max_stops=max_stops,
                                outbound_times=outbound_times,
                                return_times=return_times,
                                deep_search=deep_search,
                            ):
                                cache_hits += 1
                            else:
                                rt_planned_upper += 1
            elif verify_roundtrip_top_k > 0:
                rt_planned_upper = min(verify_roundtrip_top_k, pair_count)
        planned_calls += rt_planned_upper

        snapshot = FlightMatrixSnapshot(
            matrix_id=matrix_id,
            city=city.lower(),
            origin=norm_origin,
            destination=eff_dest,
            range_start=range_start,
            range_end=range_end,
            min_nights=min_nights,
            max_nights=max_nights,
            adults=adults,
            nonstop_only=nonstop_only,
            deep_search=deep_search,
            outbound_times=outbound_times,
            return_times=return_times,
            jpy_to_krw_rate=fx_rate,
            dry_run=dry_run,
            serpapi_calls_planned=planned_calls,
            serpapi_cache_hits=cache_hits,
            total_possible_windows=pair_count,
            json_path=str(prior_path) if prior_path.exists() else None,
        )

        if dry_run:
            for d in out_dates:
                snapshot.outbound_days[d.isoformat()] = FlightMatrixDaySnapshot(
                    flight_date=d,
                    direction="outbound",
                    origin=norm_origin,
                    destination=eff_dest,
                    time_window=outbound_times,
                    status="dry_run",
                )
            for d in ret_dates:
                snapshot.return_days[d.isoformat()] = FlightMatrixDaySnapshot(
                    flight_date=d,
                    direction="return",
                    origin=eff_dest,
                    destination=norm_origin,
                    time_window=return_times,
                    status="dry_run",
                )
            rt_msg = ""
            if verify_all_roundtrip:
                rt_msg = f" + 왕복 전수 검증 최대 {rt_planned_upper}회"
            elif verify_roundtrip_top_k > 0:
                rt_msg = f" + 왕복 상위 {min(verify_roundtrip_top_k, pair_count)}개 구간 검증(최대 {rt_planned_upper}회)"
            if include_naver:
                rt_msg += " + 네이버 항공권 로컬 조회(SerpApi 0회)"
            snapshot.notes.append(
                f"dry_run: 출발 {len(out_dates)}일 + 귀국 {len(ret_dates)}일 = 편도 {len(out_dates) + len(ret_dates)}회 조회로 "
                f"총 {pair_count}개 왕복 조합 계산 가능{rt_msg} (신규 SerpApi 호출 예상 최대 {planned_calls}회 / 캐시 히트 {cache_hits}회)."
            )
            return snapshot

        calls_made = 0
        price_changes: list[dict[str, object]] = []

        def _apply_diff(
            direction: str,
            iso: str,
            day_snap: FlightMatrixDaySnapshot,
            prior_bucket: dict[str, FlightMatrixDaySnapshot],
        ) -> None:
            prior_day = prior_bucket.get(iso)
            if prior_day is None:
                return
            prev = prior_day.lowest_price_krw
            curr = day_snap.lowest_price_krw
            if prev == curr:
                # Preserve prior real delta when refreshed price is unchanged
                day_snap.previous_lowest_krw = prior_day.previous_lowest_krw or prev
                day_snap.price_delta_krw = prior_day.price_delta_krw
                return
            day_snap.previous_lowest_krw = prev
            if prev is not None and curr is not None:
                delta = curr - prev
                day_snap.price_delta_krw = delta
                price_changes.append(
                    {
                        "direction": direction,
                        "date": iso,
                        "previous_krw": prev,
                        "current_krw": curr,
                        "delta_krw": delta,
                    }
                )
            else:
                # Track availability transitions (None -> priced or priced -> sold out)
                price_changes.append(
                    {
                        "direction": direction,
                        "date": iso,
                        "previous_krw": prev,
                        "current_krw": curr,
                        "event": "appeared" if curr is not None else "unavailable",
                    }
                )

        # Reuse one AsyncClient (keep-alive TLS session) across all outbound + return days
        async with httpx.AsyncClient(timeout=25.0) as shared_client:
            # 1. Fetch outbound days
            for d in out_dates:
                day_snap, live = await self.flights_provider.search_oneway_day(
                    direction="outbound",
                    origin=norm_origin,
                    arrival_id=eff_dest,
                    flight_date=d,
                    adults=adults,
                    nonstop_only=nonstop_only,
                    max_stops=max_stops,
                    outbound_times=outbound_times,
                    jpy_to_krw_rate=fx_rate,
                    force_refresh=force_refresh,
                    mock=mock,
                    max_offers=max_offers_per_day,
                    deep_search=deep_search,
                    http_client=None if self.flights_provider._client is not None else shared_client,
                )
                if live:
                    calls_made += 1
                iso = d.isoformat()
                if prior_snap:
                    _apply_diff("outbound", iso, day_snap, prior_snap.outbound_days)
                snapshot.outbound_days[iso] = day_snap

            # 2. Fetch return days
            for d in ret_dates:
                day_snap, live = await self.flights_provider.search_oneway_day(
                    direction="return",
                    origin=eff_dest,
                    arrival_id=norm_origin,
                    flight_date=d,
                    adults=adults,
                    nonstop_only=nonstop_only,
                    max_stops=max_stops,
                    outbound_times=return_times,
                    jpy_to_krw_rate=fx_rate,
                    force_refresh=force_refresh,
                    mock=mock,
                    max_offers=max_offers_per_day,
                    deep_search=deep_search,
                    http_client=None if self.flights_provider._client is not None else shared_client,
                )
                if live:
                    calls_made += 1
                iso = d.isoformat()
                if prior_snap:
                    _apply_diff("return", iso, day_snap, prior_snap.return_days)
                snapshot.return_days[iso] = day_snap

            # 3. Optional hybrid round-trip verification (Google Flights RT + Naver Flights RT)
            # Preserve prior roundtrip_fares when force_refresh=False so partial updates never wipe data.
            if prior_snap is not None and not force_refresh and prior_snap.roundtrip_fares:
                snapshot.roundtrip_fares = {
                    k: [f.model_copy() for f in v]
                    for k, v in prior_snap.roundtrip_fares.items()
                }

            all_pairs = self.query_combinations(snapshot, top_k=500)
            snapshot.total_possible_windows = len(all_pairs)
            do_google_rt = verify_all_roundtrip or verify_roundtrip_top_k > 0
            if do_google_rt or include_naver:
                eff_k = verify_roundtrip_top_k if verify_roundtrip_top_k > 0 else 3
                candidates = select_hybrid_candidate_windows(
                    all_pairs,
                    top_k=eff_k,
                    verify_all=verify_all_roundtrip,
                )
                active_naver = (
                    naver_provider
                    or (NaverFlightsBrowserProvider(self.settings, self.cache) if include_naver else None)
                )
                for out_d, ret_d, n_nights in candidates:
                    win_key = f"{out_d.isoformat()}~{ret_d.isoformat()}"
                    existing = list(snapshot.roundtrip_fares.get(win_key, []))
                    refreshed_sources: set[str] = set()
                    new_fares: list[UnifiedFlightFare] = []

                    if do_google_rt:
                        try:
                            rt_res, rt_live = await self.flights_provider.search_window(
                                city=city,
                                origin=norm_origin,
                                outbound_date=out_d,
                                return_date=ret_d,
                                adults=adults,
                                nonstop_only=nonstop_only,
                                max_stops=max_stops,
                                outbound_times=outbound_times,
                                return_times=return_times,
                                arrival_id=eff_dest,
                                jpy_to_krw_rate=fx_rate,
                                force_refresh=force_refresh,
                                mock=mock,
                                max_offers=3,
                                deep_search=deep_search,
                                http_client=(
                                    None if self.flights_provider._client is not None else shared_client
                                ),
                            )
                            if rt_live:
                                calls_made += 1
                            refreshed_sources.add("google_flights")
                            for offer in rt_res.offers[:3]:
                                out_sum = ""
                                if offer.legs:
                                    l0 = offer.legs[0]
                                    out_sum = (
                                        f"{l0.departure_airport_id} {l0.departure_time}->"
                                        f"{l0.arrival_airport_id} {l0.arrival_time} {l0.airline}"
                                    ).strip()
                                new_fares.append(
                                    UnifiedFlightFare(
                                        outbound_date=out_d,
                                        return_date=ret_d,
                                        nights=n_nights,
                                        ticketing_type="google_roundtrip",
                                        source_site="google_flights",
                                        payment_condition="unconditional",
                                        total_price_krw=offer.price_krw,
                                        total_price_jpy=offer.price_jpy,
                                        airlines=list(offer.airlines),
                                        outbound_summary=out_sum,
                                        return_summary="서버 시간필터 적용(귀국편 상세 미반환)",
                                        return_detail_level="server_filtered",
                                        stops=offer.stops,
                                        booking_url=offer.booking_url,
                                        from_cache=offer.from_cache,
                                    )
                                )
                        except Exception as exc:  # noqa: BLE001
                            snapshot.notes.append(f"왕복 검증 실패({win_key}): {exc}")

                    if include_naver and active_naver is not None:
                        try:
                            n_fares, _n_cached, n_note = await active_naver.search_roundtrip_window(
                                city=city,
                                origin=norm_origin,
                                arrival_id=eff_dest,
                                outbound_date=out_d,
                                return_date=ret_d,
                                adults=adults,
                                nonstop_only=nonstop_only,
                                outbound_times=outbound_times,
                                return_times=return_times,
                                include_card_discounts=True,
                                jpy_to_krw_rate=fx_rate,
                                max_offers=3,
                                force_refresh=force_refresh,
                                mock=mock,
                            )
                            refreshed_sources.add("naver_flights")
                            new_fares.extend(n_fares)
                            if n_note:
                                snapshot.notes.append(f"네이버({win_key}): {n_note}")
                        except ChallengeDetectedError as exc:
                            snapshot.notes.append(f"네이버 보안확인 감지({win_key}) — 우회 없이 중단: {exc}")
                            include_naver = False
                        except Exception as exc:  # noqa: BLE001
                            snapshot.notes.append(f"네이버 조회 건너뜀({win_key}): {exc}")

                    if refreshed_sources:
                        kept = [f for f in existing if f.source_site not in refreshed_sources]
                        merged = kept + new_fares
                        if merged:
                            snapshot.roundtrip_fares[win_key] = merged
                        elif win_key in snapshot.roundtrip_fares:
                            del snapshot.roundtrip_fares[win_key]

            snapshot.verified_roundtrip_windows = len(snapshot.roundtrip_fares)
            if (do_google_rt or include_naver or snapshot.roundtrip_fares) and (
                snapshot.verified_roundtrip_windows < snapshot.total_possible_windows
            ):
                snapshot.notes.append(
                    f"왕복 검증 커버리지: {snapshot.verified_roundtrip_windows}/{snapshot.total_possible_windows}개 구간 "
                    "(미검증 구간에 왕복 특가가 존재할 수 있음 — 전수 확인은 verify_all_roundtrip=True)."
                )

        snapshot.serpapi_calls_made = calls_made
        snapshot.price_changes = price_changes
        saved_path = self._save_matrix(snapshot)
        snapshot.notes.append(
            f"편도 매트릭스 저장 완료: {saved_path.name} "
            f"(출발 {len(out_dates)}일 + 귀국 {len(ret_dates)}일 → {pair_count}개 조합, SerpApi 실행 {calls_made}회)"
        )
        if prior_snap is not None:
            if price_changes:
                snapshot.notes.append(
                    f"직전 스냅샷 대비 가격 변동 {len(price_changes)}건 감지."
                )
            else:
                snapshot.notes.append("직전 스냅샷 대비 가격 변동 없음.")
        return snapshot

    def query_combinations(
        self,
        snapshot: FlightMatrixSnapshot,
        *,
        min_nights: int | None = None,
        max_nights: int | None = None,
        max_total_krw: int | None = None,
        same_airline_only: bool = False,
        include_airlines: list[str] | None = None,
        exclude_airlines: list[str] | None = None,
        exclude_outbound_dates: list[str] | None = None,
        exclude_return_dates: list[str] | None = None,
        top_k: int = 10,
    ) -> list[FlightMatrixPair]:
        """Locally combine cached outbound + return legs with 0 API calls."""
        eff_min = min_nights if min_nights is not None else snapshot.min_nights
        eff_max = (
            max_nights
            if max_nights is not None
            else (snapshot.max_nights or (snapshot.range_end - snapshot.range_start).days)
        )
        inc_set = {a.strip().lower() for a in (include_airlines or []) if a.strip()}
        exc_set = {a.strip().lower() for a in (exclude_airlines or []) if a.strip()}
        exc_out = set(exclude_outbound_dates or [])
        exc_ret = set(exclude_return_dates or [])

        def _airline_ok(name: str) -> bool:
            low = name.strip().lower()
            if inc_set and not any(tok in low for tok in inc_set):
                return False
            if exc_set and any(tok in low for tok in exc_set):
                return False
            return True

        best_per_window: list[FlightMatrixPair] = []
        for out_iso, out_day in sorted(snapshot.outbound_days.items()):
            if out_iso in exc_out or not out_day.offers:
                continue
            out_candidates = [o for o in out_day.offers if _airline_ok(o.airline)]
            if not out_candidates:
                continue
            for ret_iso, ret_day in sorted(snapshot.return_days.items()):
                if ret_iso in exc_ret or not ret_day.offers:
                    continue
                nights = (ret_day.flight_date - out_day.flight_date).days
                if nights < eff_min or nights > eff_max:
                    continue
                ret_candidates = [r for r in ret_day.offers if _airline_ok(r.airline)]
                if not ret_candidates:
                    continue

                # Pick cheapest valid (out_leg, ret_leg) pair for this date window
                best_pair: tuple[int, Any, Any] | None = None
                for o_leg in out_candidates:
                    for r_leg in ret_candidates:
                        if same_airline_only and o_leg.airline.lower() != r_leg.airline.lower():
                            continue
                        tot = o_leg.price_krw + r_leg.price_krw
                        if max_total_krw is not None and tot > max_total_krw:
                            continue
                        if best_pair is None or tot < best_pair[0]:
                            best_pair = (tot, o_leg, r_leg)

                if best_pair is None:
                    continue
                tot_krw, o_leg, r_leg = best_pair
                tot_jpy = o_leg.price_jpy + r_leg.price_jpy
                day_delta: int | None = None
                if out_day.price_delta_krw is not None or ret_day.price_delta_krw is not None:
                    day_delta = (out_day.price_delta_krw or 0) + (ret_day.price_delta_krw or 0)

                best_per_window.append(
                    FlightMatrixPair(
                        outbound_date=out_day.flight_date,
                        return_date=ret_day.flight_date,
                        nights=nights,
                        total_price_krw=tot_krw,
                        total_price_jpy=tot_jpy,
                        same_airline=(o_leg.airline.lower() == r_leg.airline.lower()),
                        outbound=o_leg,
                        inbound=r_leg,
                        price_delta_krw=day_delta,
                    )
                )

        best_per_window.sort(key=lambda p: (p.total_price_krw, -p.nights, p.outbound_date))
        if best_per_window:
            cheapest = best_per_window[0].total_price_krw
            for p in best_per_window:
                p.delta_from_cheapest_krw = p.total_price_krw - cheapest
        return best_per_window[: max(1, top_k)]

    def query_unified_fares(
        self,
        snapshot: FlightMatrixSnapshot,
        *,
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
        sort_by_effective: bool = True,
        top_k: int = 10,
    ) -> dict[str, Any]:
        """Combine one-way split + round-trip (Google/Naver) fares locally with 0 API calls."""
        eff_min = min_nights if min_nights is not None else snapshot.min_nights
        eff_max = (
            max_nights
            if max_nights is not None
            else (snapshot.max_nights or (snapshot.range_end - snapshot.range_start).days)
        )
        type_filter = {t.strip().lower() for t in (ticketing_types or []) if t.strip()}
        inc_set = {a.strip().lower() for a in (include_airlines or []) if a.strip()}
        exc_set = {a.strip().lower() for a in (exclude_airlines or []) if a.strip()}
        exc_out = set(exclude_outbound_dates or [])
        exc_ret = set(exclude_return_dates or [])

        def _airlines_ok(airlines: list[str]) -> bool:
            if not inc_set and not exc_set:
                return True
            if not airlines:
                return not bool(inc_set)
            low_list = [a.strip().lower() for a in airlines if a.strip()]
            if inc_set and not any(tok in al for al in low_list for tok in inc_set):
                return False
            if exc_set and any(tok in al for al in low_list for tok in exc_set):
                return False
            return True

        all_fares: list[UnifiedFlightFare] = []

        # 1. Enumerate ALL valid one-way split (out_leg, ret_leg) candidates
        # (Never prune by base fare before transit/baggage/FX enrichment!)
        ow_min_by_window: dict[str, int] = {}
        for out_iso, out_day in sorted(snapshot.outbound_days.items()):
            if out_iso in exc_out or not out_day.offers:
                continue
            out_candidates = [o for o in out_day.offers if _airlines_ok([o.airline])]
            if not out_candidates:
                continue
            for ret_iso, ret_day in sorted(snapshot.return_days.items()):
                if ret_iso in exc_ret or not ret_day.offers:
                    continue
                nights = (ret_day.flight_date - out_day.flight_date).days
                if nights < eff_min or nights > eff_max:
                    continue
                ret_candidates = [r for r in ret_day.offers if _airlines_ok([r.airline])]
                if not ret_candidates:
                    continue
                win_key = f"{out_iso}~{ret_iso}"
                for o in out_candidates:
                    for r in ret_candidates:
                        same = o.airline.lower() == r.airline.lower()
                        if same_airline_only and not same:
                            continue
                        tot_krw = o.price_krw + r.price_krw
                        prev_min = ow_min_by_window.get(win_key)
                        if prev_min is None or tot_krw < prev_min:
                            ow_min_by_window[win_key] = tot_krw
                        t_type = "oneway_split_same" if same else "oneway_split_cross"
                        if type_filter and t_type not in type_filter:
                            continue
                        out_fno = f" {o.flight_number}" if o.flight_number else ""
                        ret_fno = f" {r.flight_number}" if r.flight_number else ""
                        airlines = list(dict.fromkeys([o.airline, r.airline]))
                        all_fares.append(
                            UnifiedFlightFare(
                                outbound_date=out_day.flight_date,
                                return_date=ret_day.flight_date,
                                nights=nights,
                                ticketing_type=t_type,
                                source_site="google_flights",
                                payment_condition="unconditional",
                                total_price_krw=tot_krw,
                                total_price_jpy=o.price_jpy + r.price_jpy,
                                airlines=airlines,
                                outbound_summary=f"{o.dep_airport} {o.dep_time}->{o.arr_airport} {o.arr_time} {o.airline}{out_fno} (₩{o.price_krw:,})",
                                return_summary=f"{r.dep_airport} {r.dep_time}->{r.arr_airport} {r.arr_time} {r.airline}{ret_fno} (₩{r.price_krw:,})",
                                return_detail_level="exact",
                                stops=max(o.stops, r.stops),
                            )
                        )

        # 2. Cached round-trip fares (Google Flights RT + Naver Flights RT)
        for rt_list in snapshot.roundtrip_fares.values():
            for f in rt_list:
                if f.outbound_date.isoformat() in exc_out or f.return_date.isoformat() in exc_ret:
                    continue
                if f.nights < eff_min or f.nights > eff_max:
                    continue
                if type_filter and f.ticketing_type.lower() not in type_filter:
                    continue
                if not include_card_discounts and f.payment_condition == "card_discount":
                    continue
                if same_airline_only and len(set(a.lower() for a in f.airlines)) > 1:
                    continue
                if not _airlines_ok(f.airlines):
                    continue
                all_fares.append(f.model_copy())

        # 3. Enrich EVERY candidate FIRST (transit, baggage, FX fee, risk tag, return hint)
        enriched_all: list[UnifiedFlightFare] = []
        for f in all_fares:
            arr_ap, ret_ap = extract_airports_from_summary(f.outbound_summary, f.return_summary)
            if not arr_ap and snapshot.destination:
                arr_ap = snapshot.destination.split(",")[0].strip().upper()
            f.arrival_airport = arr_ap
            f.return_airport = ret_ap or arr_ap

            if f.ticketing_type == "oneway_split_cross":
                f.risk_tag = "self_transfer"
            elif f.ticketing_type == "oneway_split_same":
                f.risk_tag = "separate_tickets"

            # Infer return leg hint locally from matrix for server-filtered Google RT (0 API calls)
            if f.ticketing_type == "google_roundtrip" and f.return_detail_level == "server_filtered":
                ret_day = snapshot.return_days.get(f.return_date.isoformat())
                if ret_day and ret_day.offers:
                    al_lows = {a.strip().lower() for a in f.airlines if a.strip()}
                    match_leg = next(
                        (
                            lg
                            for lg in ret_day.offers
                            if lg.airline.strip().lower() in al_lows
                        ),
                        ret_day.offers[0],
                    )
                    f.inferred_return_hint = (
                        f"매트릭스 추정: {match_leg.dep_airport} {match_leg.dep_time}->"
                        f"{match_leg.arr_airport} {match_leg.arr_time} {match_leg.airline}"
                    )
                    if not ret_ap and match_leg.dep_airport:
                        f.return_airport = match_leg.dep_airport

            # Checked baggage normalization
            bag_est = estimate_baggage_addon(
                f.airlines,
                baggage_note=f.baggage_note,
                require_checked_baggage=require_checked_baggage,
            )
            f.baggage_addon_krw = bag_est.addon_roundtrip_krw

            # Airport <-> Urban Hub round-trip transit cost & one-way duration
            if transit_mode != "none" and f.arrival_airport:
                tr_est = estimate_airport_transit(
                    f.arrival_airport,
                    snapshot.city,
                    departure_airport=f.return_airport,
                    area_name=target_area,
                    mode=transit_mode,
                    jpy_to_krw_rate=snapshot.jpy_to_krw_rate,
                )
                if tr_est is not None:
                    f.transit_rt_krw = tr_est.roundtrip_krw
                    f.transit_min_oneway = tr_est.oneway_minutes
                    f.transit_route = f"{tr_est.hub_label_ko}({tr_est.route_label})"

            # Optional 1.5% foreign card FX fee on JPY-billed return leg for split one-way tickets
            if include_fx_fee and f.ticketing_type.startswith("oneway_split"):
                f.fx_fee_krw = int(round((f.total_price_krw * 0.5) * 0.015))
            else:
                f.fx_fee_krw = 0

            f.effective_total_krw = (
                f.total_price_krw + f.transit_rt_krw + f.baggage_addon_krw + f.fx_fee_krw
            )
            enriched_all.append(f)

        sort_key_fn = (
            (lambda x: x.effective_total_krw if x.effective_total_krw is not None else x.total_price_krw)
            if sort_by_effective
            else (lambda x: x.total_price_krw)
        )

        # 4. Apply max_total_krw AFTER enrichment (consistent with ranking metric)
        if max_total_krw is not None:
            enriched_all = [f for f in enriched_all if sort_key_fn(f) <= max_total_krw]

        # 5. Deduplicate AFTER enrichment keeping lowest effective total per (dates, type, pay)
        dedup: dict[tuple[date, date, str, str], UnifiedFlightFare] = {}
        for f in enriched_all:
            key = (f.outbound_date, f.return_date, f.ticketing_type, f.payment_condition)
            prev = dedup.get(key)
            if prev is None or sort_key_fn(f) < sort_key_fn(prev):
                dedup[key] = f

        sorted_fares = sorted(
            dedup.values(),
            key=lambda f: (
                sort_key_fn(f),
                0 if f.payment_condition == "unconditional" else 1,
                -f.nights,
                f.outbound_date,
            ),
        )
        if sorted_fares:
            cheapest = sort_key_fn(sorted_fares[0])
            for f in sorted_fares:
                f.delta_from_cheapest_krw = sort_key_fn(f) - cheapest

        best_uncond = next(
            (f for f in sorted_fares if f.payment_condition == "unconditional"), None
        )
        best_cond = next(
            (f for f in sorted_fares if f.payment_condition == "card_discount"), None
        )
        by_type: dict[str, UnifiedFlightFare] = {}
        for f in sorted_fares:
            if f.ticketing_type not in by_type:
                by_type[f.ticketing_type] = f

        verified_keys = set(snapshot.roundtrip_fares.keys())
        unverified_ow = [
            min_krw for wk, min_krw in ow_min_by_window.items() if wk not in verified_keys
        ]
        coverage: dict[str, Any] = {
            "verified_roundtrip_windows": snapshot.verified_roundtrip_windows,
            "total_possible_windows": snapshot.total_possible_windows or len(ow_min_by_window),
            "unverified_windows": len(unverified_ow),
        }
        if unverified_ow:
            coverage["min_unverified_ow_krw"] = min(unverified_ow)

        now_utc = datetime.now(timezone.utc)
        snap_dt = snapshot.updated_at
        if snap_dt.tzinfo is None:
            snap_dt = snap_dt.replace(tzinfo=timezone.utc)
        age_sec = max(0.0, (now_utc - snap_dt).total_seconds())
        ttl_sec = int(getattr(self.settings, "flight_cache_ttl_seconds", 3600))
        freshness: dict[str, Any] = {
            "updated_at": snapshot.updated_at.isoformat(),
            "age_minutes": int(round(age_sec / 60.0)),
            "ttl_minutes": int(round(ttl_sec / 60.0)),
            "is_stale": age_sec > ttl_sec,
        }

        return {
            "fares": sorted_fares[: max(1, top_k)],
            "best_unconditional": best_uncond,
            "best_conditional": best_cond,
            "by_ticketing_type": by_type,
            "coverage": coverage,
            "freshness": freshness,
        }
