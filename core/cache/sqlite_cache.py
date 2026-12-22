"""SQLite TTL cache keyed by deterministic SHA-256 hash of request parameters."""

from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any


SENSITIVE_PARAM_KEYS = frozenset(
    {
        "api_key",
        "apikey",
        "applicationid",
        "application_id",
        "accesskey",
        "access_key",
        "token",
        "authorization",
        "secret",
    }
)


def sanitize_params_for_hash(params: dict[str, Any]) -> dict[str, Any]:
    """Strip any credential fields before computing cache keys or persisting metadata."""
    cleaned: dict[str, Any] = {}
    for k, v in sorted(params.items()):
        if k.lower() in SENSITIVE_PARAM_KEYS:
            continue
        if isinstance(v, dict):
            cleaned[k] = sanitize_params_for_hash(v)
        elif isinstance(v, (list, tuple)):
            cleaned[k] = [
                sanitize_params_for_hash(item) if isinstance(item, dict) else item
                for item in v
            ]
        else:
            cleaned[k] = v
    return cleaned


def make_cache_key(namespace: str, params: dict[str, Any]) -> str:
    """Create a deterministic SHA-256 cache key from namespace and sanitized parameters."""
    sanitized = sanitize_params_for_hash(params)
    canonical = json.dumps(
        {"ns": namespace, "params": sanitized},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"{namespace}:{digest}"


class SQLiteCache:
    """Lightweight local SQLite cache supporting per-entry TTL and quota inspection."""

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
                CREATE TABLE IF NOT EXISTS http_cache (
                    cache_key TEXT PRIMARY KEY,
                    namespace TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_http_cache_ns ON http_cache(namespace)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_http_cache_exp ON http_cache(expires_at)"
            )

    def get(self, cache_key: str, *, now: float | None = None) -> Any | None:
        """Return deserialized JSON payload if key exists and is not expired."""
        ts = time.time() if now is None else now
        with self._connection() as conn:
            row = conn.execute(
                "SELECT payload_json, expires_at FROM http_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
            if row is None:
                return None
            if float(row["expires_at"]) <= ts:
                conn.execute("DELETE FROM http_cache WHERE cache_key = ?", (cache_key,))
                return None
            return json.loads(row["payload_json"])

    def has_valid(self, cache_key: str, *, now: float | None = None) -> bool:
        """Check whether a valid unexpired cache entry exists without deserializing."""
        ts = time.time() if now is None else now
        with self._connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM http_cache WHERE cache_key = ? AND expires_at > ?",
                (cache_key, ts),
            ).fetchone()
            return row is not None

    def set(
        self,
        cache_key: str,
        namespace: str,
        payload: Any,
        ttl_seconds: int,
        *,
        now: float | None = None,
    ) -> None:
        """Serialize and store payload with TTL."""
        if ttl_seconds <= 0:
            return
        ts = time.time() if now is None else now
        expires_at = ts + ttl_seconds
        serialized = json.dumps(payload, ensure_ascii=False, default=str)
        with self._connection() as conn:
            conn.execute(
                """
                INSERT INTO http_cache (cache_key, namespace, payload_json, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    namespace = excluded.namespace,
                    payload_json = excluded.payload_json,
                    created_at = excluded.created_at,
                    expires_at = excluded.expires_at
                """,
                (cache_key, namespace, serialized, ts, expires_at),
            )

    def prune_expired(self, *, now: float | None = None) -> int:
        """Delete expired cache entries in bulk and return removed row count."""
        ts = time.time() if now is None else now
        with self._connection() as conn:
            cur = conn.execute("DELETE FROM http_cache WHERE expires_at <= ?", (ts,))
            return cur.rowcount

    def clear(self, namespace: str | None = None) -> int:
        """Delete cached entries (all or for a specific namespace). Returns deleted count."""
        with self._connection() as conn:
            if namespace:
                cur = conn.execute(
                    "DELETE FROM http_cache WHERE namespace = ?", (namespace,)
                )
            else:
                cur = conn.execute("DELETE FROM http_cache")
            return cur.rowcount

    def stats(self, *, now: float | None = None) -> dict[str, Any]:
        """Return counts of active and expired entries grouped by namespace."""
        ts = time.time() if now is None else now
        with self._connection() as conn:
            rows = conn.execute(
                """
                SELECT
                    namespace,
                    COUNT(*) AS total_entries,
                    SUM(CASE WHEN expires_at > ? THEN 1 ELSE 0 END) AS active_entries
                FROM http_cache
                GROUP BY namespace
                ORDER BY namespace
                """,
                (ts,),
            ).fetchall()
        by_ns = {
            row["namespace"]: {
                "total": int(row["total_entries"]),
                "active": int(row["active_entries"] or 0),
            }
            for row in rows
        }
        return {
            "db_path": str(self.db_path),
            "namespaces": by_ns,
            "total_active": sum(v["active"] for v in by_ns.values()),
        }
