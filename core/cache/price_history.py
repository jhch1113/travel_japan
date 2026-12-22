"""SQLite price history tracker for detecting stay price drops over time."""

from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core.models.result import MergedStay


class PriceHistoryStore:
    """Persists per-stay lowest price snapshots in SQLite and computes deltas vs previous checks."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextlib.contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connection() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS price_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    city TEXT NOT NULL,
                    cluster_id TEXT NOT NULL,
                    canonical_name TEXT NOT NULL,
                    checkin TEXT NOT NULL,
                    checkout TEXT NOT NULL,
                    nights INTEGER NOT NULL,
                    best_provider TEXT NOT NULL,
                    best_total_jpy INTEGER NOT NULL,
                    best_total_krw INTEGER NOT NULL,
                    best_per_night_jpy INTEGER NOT NULL,
                    best_per_night_krw INTEGER NOT NULL,
                    rating REAL,
                    recorded_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_price_history_lookup
                ON price_history(city, cluster_id, checkin, checkout, recorded_at DESC)
                """
            )

    def annotate_and_record(
        self,
        city: str,
        stays: list[MergedStay],
        *,
        recorded_at: datetime | None = None,
    ) -> list[MergedStay]:
        """Compare stays against previous snapshots, attach delta fields, and persist new snapshots."""
        if not stays:
            return stays

        ts = (recorded_at or datetime.now(timezone.utc)).isoformat()
        city_key = city.strip().lower()
        annotated: list[MergedStay] = []

        with self._connection() as conn:
            for stay in stays:
                ci = stay.checkin.isoformat()
                co = stay.checkout.isoformat()
                prev = conn.execute(
                    """
                    SELECT best_total_jpy
                    FROM price_history
                    WHERE city = ? AND cluster_id = ? AND checkin = ? AND checkout = ?
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    (city_key, stay.cluster_id, ci, co),
                ).fetchone()

                prev_jpy: int | None = int(prev["best_total_jpy"]) if prev is not None else None
                delta_jpy: int | None = (
                    stay.best_total_jpy - prev_jpy if prev_jpy is not None else None
                )

                # Record snapshot whenever no previous entry exists or price/provider changed
                should_insert = prev_jpy is None or prev_jpy != stay.best_total_jpy
                if should_insert:
                    conn.execute(
                        """
                        INSERT INTO price_history (
                            city, cluster_id, canonical_name, checkin, checkout, nights,
                            best_provider, best_total_jpy, best_total_krw,
                            best_per_night_jpy, best_per_night_krw, rating, recorded_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            city_key,
                            stay.cluster_id,
                            stay.canonical_name,
                            ci,
                            co,
                            stay.nights,
                            stay.best_provider.value,
                            stay.best_total_jpy,
                            stay.best_total_krw,
                            stay.best_per_night_jpy,
                            stay.best_per_night_krw,
                            stay.rating,
                            ts,
                        ),
                    )

                annotated.append(
                    stay.model_copy(
                        update={
                            "previous_best_jpy": prev_jpy,
                            "price_change_jpy": delta_jpy,
                        }
                    )
                )

        return annotated

    def query_latest_summary(
        self,
        *,
        city: str | None = None,
        checkin: str | None = None,
        max_per_night_krw: int | None = None,
        only_drops: bool = False,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Return latest recorded price per stay along with previous snapshot and drop amount."""
        clauses: list[str] = []
        params: list[Any] = []
        if city:
            clauses.append("city = ?")
            params.append(city.strip().lower())
        if checkin:
            clauses.append("checkin = ?")
            params.append(checkin.strip())

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connection() as conn:
            rows = conn.execute(
                f"""
                SELECT *
                FROM price_history
                {where_sql}
                ORDER BY id DESC
                """,
                params,
            ).fetchall()

        grouped: dict[tuple[str, str, str, str], list[sqlite3.Row]] = {}
        for row in rows:
            key = (row["city"], row["cluster_id"], row["checkin"], row["checkout"])
            grouped.setdefault(key, []).append(row)

        summaries: list[dict[str, Any]] = []
        for entries in grouped.values():
            latest = entries[0]
            prev = entries[1] if len(entries) > 1 else None
            prev_jpy = int(prev["best_total_jpy"]) if prev is not None else None
            curr_jpy = int(latest["best_total_jpy"])
            change_jpy = curr_jpy - prev_jpy if prev_jpy is not None else None
            min_seen_jpy = min(int(e["best_total_jpy"]) for e in entries)

            if max_per_night_krw is not None and int(latest["best_per_night_krw"]) > max_per_night_krw:
                continue
            if only_drops and (change_jpy is None or change_jpy >= 0):
                continue

            summaries.append(
                {
                    "city": latest["city"],
                    "canonical_name": latest["canonical_name"],
                    "checkin": latest["checkin"],
                    "checkout": latest["checkout"],
                    "nights": int(latest["nights"]),
                    "best_provider": latest["best_provider"],
                    "best_total_jpy": curr_jpy,
                    "best_total_krw": int(latest["best_total_krw"]),
                    "best_per_night_jpy": int(latest["best_per_night_jpy"]),
                    "best_per_night_krw": int(latest["best_per_night_krw"]),
                    "previous_best_jpy": prev_jpy,
                    "price_change_jpy": change_jpy,
                    "min_seen_jpy": min_seen_jpy,
                    "snapshots_count": len(entries),
                    "recorded_at": latest["recorded_at"],
                }
            )

        summaries.sort(key=lambda r: (r["best_total_jpy"], r["checkin"]))
        return summaries[: max(1, limit)]
