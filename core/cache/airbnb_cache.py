"""Split static-metadata vs dynamic-price local JSON cache for Airbnb listings.

Design:
- `room_metadata.json` (long TTL, default 14 days / 336h):
  Stores static facts per `room_id` that rarely change — title, entire-home flag,
  bathroom verification status/evidence, area, nearest station & walk minutes,
  coordinates, host/superhost, rating & review count.
- `price_snapshots.json` (short TTL, default 6h):
  Stores dynamic stay pricing per `(room_id, checkin, checkout, adults)` and tracks
  `previous_total_krw` / `price_delta_krw` so periodic refreshes surface only price diffs.

Zero dependencies on `interfaces/`, `mcp`, or UI frameworks.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from core.models.airbnb_detail import AirbnbDetailInspection
from core.models.offer import BathroomStatus

DEFAULT_STATIC_TTL_HOURS = 336.0  # 14 days
DEFAULT_PRICE_TTL_HOURS = 6.0


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _is_fresh(cached_at_iso: str | None, max_age_hours: float) -> bool:
    if not cached_at_iso or max_age_hours <= 0:
        return False
    try:
        ts = datetime.fromisoformat(cached_at_iso)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        age_hours = (_utcnow() - ts).total_seconds() / 3600.0
        return -0.1 <= age_hours <= max_age_hours
    except ValueError:
        return False


def make_price_key(room_id: str, checkin: date, checkout: date, adults: int = 1) -> str:
    return f"{room_id}|{checkin.isoformat()}|{checkout.isoformat()}|{adults}"


class AirbnbMetadataStore:
    """Persists Airbnb static room metadata and dynamic price snapshots in compact JSON files."""

    def __init__(self, cache_dir: Path) -> None:
        self.cache_dir = cache_dir
        self.metadata_path = cache_dir / "room_metadata.json"
        self.prices_path = cache_dir / "price_snapshots.json"

    def _read_json(self, path: Path) -> dict[str, dict[str, Any]]:
        if not path.exists():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    def _write_json(self, path: Path, data: dict[str, dict[str, Any]]) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.cache_dir), prefix=f".{path.stem}_", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def get_static_metadata(
        self, room_id: str, *, max_age_hours: float = DEFAULT_STATIC_TTL_HOURS
    ) -> dict[str, Any] | None:
        data = self._read_json(self.metadata_path)
        entry = data.get(str(room_id))
        if not entry:
            return None
        if not _is_fresh(entry.get("cached_at"), max_age_hours):
            return None
        return entry

    def get_price_snapshot(
        self,
        room_id: str,
        checkin: date,
        checkout: date,
        adults: int = 1,
        *,
        max_age_hours: float = DEFAULT_PRICE_TTL_HOURS,
    ) -> dict[str, Any] | None:
        data = self._read_json(self.prices_path)
        entry = data.get(make_price_key(room_id, checkin, checkout, adults))
        if not entry:
            return None
        if not _is_fresh(entry.get("cached_at"), max_age_hours):
            return None
        return entry

    def hydrate_detail(
        self,
        room_id: str,
        *,
        url: str,
        checkin: date,
        checkout: date,
        adults: int = 1,
        static_ttl_hours: float = DEFAULT_STATIC_TTL_HOURS,
        price_ttl_hours: float = DEFAULT_PRICE_TTL_HOURS,
    ) -> AirbnbDetailInspection | None:
        """Return a complete cached `AirbnbDetailInspection` when both static & price entries are fresh."""
        meta = self.get_static_metadata(room_id, max_age_hours=static_ttl_hours)
        if not meta or meta.get("source") == "search_card":
            return None
        price = self.get_price_snapshot(
            room_id, checkin, checkout, adults, max_age_hours=price_ttl_hours
        )
        if not price:
            return None

        nights = max(1, (checkout - checkin).days)
        try:
            bath_status = BathroomStatus(meta.get("bathroom_status", "unknown"))
        except ValueError:
            bath_status = BathroomStatus.UNKNOWN

        return AirbnbDetailInspection(
            room_id=str(room_id),
            url=url,
            checkin=checkin,
            checkout=checkout,
            nights=nights,
            status="ok",
            from_cache=True,
            title=str(meta.get("title") or ""),
            property_type_summary=str(meta.get("property_type_summary") or ""),
            is_entire_home=meta.get("is_entire_home"),
            bathroom_status=bath_status,
            bathroom_summary=str(meta.get("bathroom_summary") or ""),
            bathroom_evidence=list(meta.get("bathroom_evidence") or []),
            location_area=meta.get("location_area"),
            nearest_station_name=meta.get("nearest_station_name"),
            nearest_station_walk_min=meta.get("nearest_station_walk_min"),
            station_walk_snippets=list(meta.get("station_walk_snippets") or []),
            lat=meta.get("lat"),
            lon=meta.get("lon"),
            host_name=meta.get("host_name"),
            is_superhost=bool(meta.get("is_superhost", False)),
            is_guest_favorite=bool(meta.get("is_guest_favorite", False)),
            rating_5=meta.get("rating_5"),
            rating_10=meta.get("rating_10"),
            review_count=meta.get("review_count"),
            review_highlights=list(meta.get("review_highlights") or []),
            total_price_jpy=price.get("total_price_jpy"),
            total_price_krw=price.get("total_price_krw"),
            per_night_jpy=price.get("per_night_jpy"),
            per_night_krw=price.get("per_night_krw"),
            price_text=price.get("price_text"),
            previous_total_krw=price.get("previous_total_krw"),
            price_delta_krw=price.get("price_delta_krw"),
        )

    def save_detail(
        self,
        detail: AirbnbDetailInspection,
        *,
        adults: int = 1,
    ) -> int | None:
        """Persist static metadata + dynamic price snapshot; returns `price_delta_krw` if changed."""
        if detail.status != "ok":
            return None

        now_iso = _utcnow().isoformat()

        # 1. Upsert static room metadata
        meta_store = self._read_json(self.metadata_path)
        meta_entry: dict[str, Any] = {
            "room_id": detail.room_id,
            "source": "detail",
            "title": detail.title,
            "property_type_summary": detail.property_type_summary,
            "is_entire_home": detail.is_entire_home,
            "bathroom_status": detail.bathroom_status.value,
            "bathroom_summary": detail.bathroom_summary,
            "bathroom_evidence": detail.bathroom_evidence[:3],
            "location_area": detail.location_area,
            "nearest_station_name": detail.nearest_station_name,
            "nearest_station_walk_min": detail.nearest_station_walk_min,
            "station_walk_snippets": detail.station_walk_snippets[:3],
            "lat": detail.lat,
            "lon": detail.lon,
            "host_name": detail.host_name,
            "is_superhost": detail.is_superhost,
            "is_guest_favorite": detail.is_guest_favorite,
            "rating_5": detail.rating_5,
            "rating_10": detail.rating_10,
            "review_count": detail.review_count,
            "review_highlights": detail.review_highlights[:3],
            "cached_at": now_iso,
        }
        meta_store[detail.room_id] = {k: v for k, v in meta_entry.items() if v is not None}
        self._write_json(self.metadata_path, meta_store)

        # 2. Upsert dynamic price snapshot + compute diff against previous snapshot
        if detail.total_price_krw is None and detail.total_price_jpy is None:
            return None

        price_store = self._read_json(self.prices_path)
        pkey = make_price_key(detail.room_id, detail.checkin, detail.checkout, adults)
        prev_entry = price_store.get(pkey)
        prev_krw_raw = prev_entry.get("total_price_krw") if prev_entry else None
        delta_krw: int | None = None

        if (
            prev_krw_raw is not None
            and detail.total_price_krw is not None
            and int(prev_krw_raw) == int(detail.total_price_krw)
        ):
            # Unchanged price: preserve any previously recorded real price-change delta
            stored_prev = prev_entry.get("previous_total_krw")
            stored_delta = prev_entry.get("price_delta_krw")
            prev_krw = int(stored_prev) if stored_prev is not None else int(prev_krw_raw)
            delta_krw = int(stored_delta) if stored_delta is not None else None
            detail.previous_total_krw = prev_krw
            detail.price_delta_krw = delta_krw
        else:
            prev_krw = int(prev_krw_raw) if prev_krw_raw is not None else None
            if prev_krw is not None and detail.total_price_krw is not None:
                delta_krw = int(detail.total_price_krw) - prev_krw
                detail.previous_total_krw = prev_krw
                detail.price_delta_krw = delta_krw

        price_entry: dict[str, Any] = {
            "room_id": detail.room_id,
            "checkin": detail.checkin.isoformat(),
            "checkout": detail.checkout.isoformat(),
            "nights": detail.nights,
            "adults": adults,
            "total_price_jpy": detail.total_price_jpy,
            "total_price_krw": detail.total_price_krw,
            "per_night_jpy": detail.per_night_jpy,
            "per_night_krw": detail.per_night_krw,
            "price_text": detail.price_text,
            "previous_total_krw": prev_krw,
            "price_delta_krw": delta_krw,
            "cached_at": now_iso,
        }
        price_store[pkey] = {k: v for k, v in price_entry.items() if v is not None}
        self._write_json(self.prices_path, price_store)
        return delta_krw

    def record_search_prices_batch(
        self,
        records: list[dict[str, Any]],
        *,
        static_ttl_hours: float = DEFAULT_STATIC_TTL_HOURS,
    ) -> dict[str, tuple[dict[str, Any] | None, int | None]]:
        """Batch-persist search-card prices and stub metadata with a single read/write per file."""
        if not records:
            return {}
        now_iso = _utcnow().isoformat()
        meta_store = self._read_json(self.metadata_path)
        price_store = self._read_json(self.prices_path)
        meta_dirty = False
        price_dirty = False
        out: dict[str, tuple[dict[str, Any] | None, int | None]] = {}

        for rec in records:
            rid = str(rec["room_id"])
            ci: date = rec["checkin"]
            co: date = rec["checkout"]
            adults = int(rec.get("adults", 1))
            nights = max(1, (co - ci).days)
            total_krw = int(rec["total_price_krw"])
            pkey = make_price_key(rid, ci, co, adults)

            prev_entry = price_store.get(pkey)
            prev_krw_raw = prev_entry.get("total_price_krw") if prev_entry else None
            if prev_krw_raw is not None and int(prev_krw_raw) == total_krw:
                # Preserve prior real drop signal when price is unchanged
                stored_prev = prev_entry.get("previous_total_krw")
                stored_delta = prev_entry.get("price_delta_krw")
                prev_krw = int(stored_prev) if stored_prev is not None else int(prev_krw_raw)
                delta_krw = int(stored_delta) if stored_delta is not None else None
            else:
                prev_krw = int(prev_krw_raw) if prev_krw_raw is not None else None
                delta_krw = (total_krw - prev_krw) if prev_krw is not None else None

            price_store[pkey] = {
                k: v
                for k, v in {
                    "room_id": rid,
                    "checkin": ci.isoformat(),
                    "checkout": co.isoformat(),
                    "nights": nights,
                    "adults": adults,
                    "total_price_jpy": rec.get("total_price_jpy"),
                    "total_price_krw": total_krw,
                    "per_night_jpy": rec.get("per_night_jpy"),
                    "per_night_krw": rec.get("per_night_krw"),
                    "previous_total_krw": prev_krw,
                    "price_delta_krw": delta_krw,
                    "cached_at": now_iso,
                }.items()
                if v is not None
            }
            price_dirty = True

            # Insert lightweight search-card metadata stub ONLY if no detailed entry exists
            existing_meta = meta_store.get(rid)
            if not existing_meta or existing_meta.get("source") == "search_card":
                stub = {
                    "room_id": rid,
                    "source": "search_card",
                    "title": rec.get("title"),
                    "location_area": rec.get("area_name"),
                    "bathroom_status": rec.get("bathroom_status") or "unknown",
                    "bathroom_summary": rec.get("bath_text") or None,
                    "rating_5": rec.get("rating_5"),
                    "rating_10": (
                        round(float(rec["rating_5"]) * 2.0, 2)
                        if rec.get("rating_5") is not None
                        else None
                    ),
                    "review_count": rec.get("review_count"),
                    "lat": rec.get("lat"),
                    "lon": rec.get("lon"),
                    "cached_at": now_iso,
                }
                meta_store[rid] = {k: v for k, v in stub.items() if v is not None}
                meta_dirty = True
                out[rid] = (None, delta_krw)
            elif _is_fresh(existing_meta.get("cached_at"), static_ttl_hours):
                out[rid] = (existing_meta, delta_krw)
            else:
                out[rid] = (None, delta_krw)

        if price_dirty:
            self._write_json(self.prices_path, price_store)
        if meta_dirty:
            self._write_json(self.metadata_path, meta_store)
        return out

    def record_search_price(
        self,
        *,
        room_id: str,
        checkin: date,
        checkout: date,
        adults: int,
        total_price_jpy: int,
        total_price_krw: int,
        per_night_jpy: int,
        per_night_krw: int,
        title: str | None = None,
        area_name: str | None = None,
        bath_text: str | None = None,
        bathroom_status: str | None = None,
        rating_5: float | None = None,
        review_count: int | None = None,
        lat: float | None = None,
        lon: float | None = None,
        static_ttl_hours: float = DEFAULT_STATIC_TTL_HOURS,
    ) -> tuple[dict[str, Any] | None, int | None]:
        """Record one search-card price (delegates to batch helper)."""
        res = self.record_search_prices_batch(
            [
                {
                    "room_id": room_id,
                    "checkin": checkin,
                    "checkout": checkout,
                    "adults": adults,
                    "total_price_jpy": total_price_jpy,
                    "total_price_krw": total_price_krw,
                    "per_night_jpy": per_night_jpy,
                    "per_night_krw": per_night_krw,
                    "title": title,
                    "area_name": area_name,
                    "bath_text": bath_text,
                    "bathroom_status": bathroom_status,
                    "rating_5": rating_5,
                    "review_count": review_count,
                    "lat": lat,
                    "lon": lon,
                }
            ],
            static_ttl_hours=static_ttl_hours,
        )
        return res.get(str(room_id), (None, None))

    def query_cached_rooms(
        self,
        *,
        checkin: str | None = None,
        checkout: str | None = None,
        nights: int | None = None,
        max_per_night_krw: int | None = None,
        max_total_krw: int | None = None,
        min_rating_5: float | None = None,
        area_contains: str | None = None,
        confirmed_private_only: bool = False,
        only_price_drops: bool = False,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Zero-Chrome local query joining `room_metadata.json` and `price_snapshots.json`."""
        meta_store = self._read_json(self.metadata_path)
        price_store = self._read_json(self.prices_path)

        # Group price snapshots by room_id
        prices_by_room: dict[str, list[dict[str, Any]]] = {}
        for snap in price_store.values():
            rid = str(snap.get("room_id") or "")
            if not rid:
                continue
            if checkin and snap.get("checkin") != checkin:
                continue
            if checkout and snap.get("checkout") != checkout:
                continue
            if nights is not None and snap.get("nights") != nights:
                continue
            prices_by_room.setdefault(rid, []).append(snap)

        results: list[dict[str, Any]] = []
        area_tok = area_contains.strip().lower() if area_contains else None

        for rid, meta in meta_store.items():
            if confirmed_private_only and meta.get("bathroom_status") != "confirmed_private":
                continue
            r5 = meta.get("rating_5")
            if min_rating_5 is not None and (r5 is None or float(r5) < min_rating_5):
                continue
            if area_tok:
                hay = " ".join(
                    str(meta.get(k) or "")
                    for k in ("location_area", "title", "nearest_station_name")
                ).lower()
                if area_tok not in hay:
                    continue

            snaps = prices_by_room.get(rid, [])
            if checkin or checkout or nights is not None:
                if not snaps:
                    continue
                for snap in snaps:
                    pn = snap.get("per_night_krw")
                    tot = snap.get("total_price_krw")
                    delta = snap.get("price_delta_krw")
                    if max_per_night_krw is not None and (pn is None or pn > max_per_night_krw):
                        continue
                    if max_total_krw is not None and (tot is None or tot > max_total_krw):
                        continue
                    if only_price_drops and not (delta is not None and delta < 0):
                        continue
                    results.append(self._merge_compact(meta, snap))
            else:
                # Pick latest snapshot if any
                latest = (
                    max(snaps, key=lambda s: str(s.get("cached_at") or ""))
                    if snaps
                    else None
                )
                if latest:
                    pn = latest.get("per_night_krw")
                    tot = latest.get("total_price_krw")
                    delta = latest.get("price_delta_krw")
                    if max_per_night_krw is not None and (pn is None or pn > max_per_night_krw):
                        continue
                    if max_total_krw is not None and (tot is None or tot > max_total_krw):
                        continue
                    if only_price_drops and not (delta is not None and delta < 0):
                        continue
                elif max_per_night_krw is not None or max_total_krw is not None or only_price_drops:
                    continue
                results.append(self._merge_compact(meta, latest))

        results.sort(
            key=lambda x: (
                x.get("per_night_krw") if x.get("per_night_krw") is not None else 10**9,
                -(x.get("rating_5") or 0.0),
            )
        )
        return results[: max(1, limit)]

    @staticmethod
    def _merge_compact(
        meta: dict[str, Any], snap: dict[str, Any] | None
    ) -> dict[str, Any]:
        out: dict[str, Any] = {
            "room_id": meta.get("room_id"),
            "source": meta.get("source") if meta.get("source") == "search_card" else None,
            "title": meta.get("title"),
            "area": meta.get("location_area"),
            "station": meta.get("nearest_station_name"),
            "walk_min": meta.get("nearest_station_walk_min"),
            "bath": meta.get("bathroom_status"),
            "bath_summary": meta.get("bathroom_summary"),
            "rating_5": meta.get("rating_5"),
            "reviews": meta.get("review_count"),
            "superhost": True if meta.get("is_superhost") else None,
            "lat": meta.get("lat"),
            "lon": meta.get("lon"),
        }
        if snap:
            out.update(
                {
                    "dates": f"{snap.get('checkin')}~{snap.get('checkout')}",
                    "nights": snap.get("nights"),
                    "total_krw": snap.get("total_price_krw"),
                    "per_night_krw": snap.get("per_night_krw"),
                    "price_delta_krw": snap.get("price_delta_krw")
                    if snap.get("price_delta_krw")
                    else None,
                }
            )
        return {k: v for k, v in out.items() if v is not None}

    def stats(self) -> dict[str, Any]:
        meta = self._read_json(self.metadata_path)
        prices = self._read_json(self.prices_path)
        return {
            "metadata_path": str(self.metadata_path),
            "prices_path": str(self.prices_path),
            "cached_rooms": len(meta),
            "cached_price_snapshots": len(prices),
        }
