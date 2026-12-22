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
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx

from core.cache.sqlite_cache import SQLiteCache
from core.config import AppSettings
from core.models.flight import (
    FlightMatrixDaySnapshot,
    FlightMatrixPair,
    FlightMatrixSnapshot,
)
from core.pricing.fx_rate import fetch_live_jpy_to_krw_rate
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
            ):
                cache_hits += 1
            else:
                planned_calls += 1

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
            outbound_times=outbound_times,
            return_times=return_times,
            jpy_to_krw_rate=fx_rate,
            dry_run=dry_run,
            serpapi_calls_planned=planned_calls,
            serpapi_cache_hits=cache_hits,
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
            snapshot.notes.append(
                f"dry_run: 출발 {len(out_dates)}일 + 귀국 {len(ret_dates)}일 = 편도 {len(out_dates) + len(ret_dates)}회 조회로 "
                f"총 {pair_count}개 왕복 조합 계산 가능 (신규 SerpApi 호출 {planned_calls}회 / 캐시 히트 {cache_hits}회)."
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
                    http_client=None if self.flights_provider._client is not None else shared_client,
                )
                if live:
                    calls_made += 1
                iso = d.isoformat()
                if prior_snap:
                    _apply_diff("return", iso, day_snap, prior_snap.return_days)
                snapshot.return_days[iso] = day_snap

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
