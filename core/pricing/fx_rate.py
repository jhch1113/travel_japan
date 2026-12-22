"""Free live JPY->KRW exchange rate loader with 24-hour SQLite caching and safe fallback."""

from __future__ import annotations

from typing import Any

import httpx

from core.cache.sqlite_cache import SQLiteCache, make_cache_key


FX_TTL_SECONDS = 86400  # 24 hours
PRIMARY_FX_URL = "https://open.er-api.com/v6/latest/JPY"
FALLBACK_FX_URL = "https://api.frankfurter.app/latest?from=JPY&to=KRW"


def _extract_krw_rate(payload: Any) -> float | None:
    if not isinstance(payload, dict):
        return None
    rates = payload.get("rates")
    if isinstance(rates, dict) and rates.get("KRW") is not None:
        try:
            val = float(rates["KRW"])
            if 5.0 <= val <= 20.0:  # Sanity bounds for JPY -> KRW
                return round(val, 4)
        except (TypeError, ValueError):
            return None
    return None


async def fetch_live_jpy_to_krw_rate(
    cache: SQLiteCache,
    *,
    fallback_rate: float = 8.31,
    force_refresh: bool = False,
    http_client: httpx.AsyncClient | None = None,
) -> tuple[float, str]:
    """Return (jpy_to_krw_rate, source_label), preferring 24h SQLite cache then free FX APIs."""
    cache_key = make_cache_key("fx_jpy_krw_v1", {"base": "JPY", "target": "KRW"})
    if not force_refresh:
        cached = cache.get(cache_key)
        if isinstance(cached, dict) and isinstance(cached.get("rate"), (int, float)):
            return float(cached["rate"]), f"cached({cached.get('source', 'fx')})"

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(
        timeout=8.0,
        headers={"User-Agent": "StayFinder-Japan-Local/0.1"},
    )
    try:
        for url, label in (
            (PRIMARY_FX_URL, "open.er-api.com"),
            (FALLBACK_FX_URL, "frankfurter.app"),
        ):
            try:
                resp = await client.get(url)
                resp.raise_for_status()
                rate = _extract_krw_rate(resp.json())
                if rate is not None:
                    cache.set(
                        cache_key,
                        "fx_jpy_krw_v1",
                        {"rate": rate, "source": label},
                        ttl_seconds=FX_TTL_SECONDS,
                    )
                    return rate, label
            except Exception:  # noqa: BLE001
                continue
    finally:
        if owns_client:
            await client.aclose()

    return fallback_rate, "fallback_config"
