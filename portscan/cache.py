"""SQLite 缓存层（V1.1，PRD §7.2）。

只缓存公开市场字段（行情/资金/公告/事件），不缓存持仓成本、数量与任何计算结果。
TTL 按维度区分：行情与资金短、公告与事件长。
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from .models import Dim

DEFAULT_DIR = Path(__file__).resolve().parent.parent / "data"

TTL: dict[str, int] = {
    Dim.QUOTE.value: 60,
    Dim.FLOW.value: 60,
    Dim.NOTICE.value: 1800,
    Dim.EVENTS.value: 1800,
    Dim.FINANCE.value: 1800,
    Dim.SECTOR.value: 60,
    "概况": 1800,   # 所属行业 + 业绩预告，被风险事件/板块联动共用
}


class Cache:
    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else DEFAULT_DIR / "portscan.db"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS cache ("
            " key TEXT PRIMARY KEY, dim TEXT NOT NULL, code TEXT NOT NULL,"
            " payload TEXT NOT NULL, created_at REAL NOT NULL)"
        )
        return conn

    def _init(self) -> None:
        with self._conn() as conn:
            conn.execute("CREATE INDEX IF NOT EXISTS idx_cache_created ON cache(created_at)")

    def get(self, dim: str, code: str) -> dict | None:
        ttl = TTL.get(dim)
        if not ttl:
            return None
        with self._conn() as conn:
            row = conn.execute(
                "SELECT payload, created_at FROM cache WHERE key = ?", (f"{dim}|{code}",)
            ).fetchone()
        if not row:
            return None
        payload, created = row
        if time.time() - created > ttl:
            return None
        try:
            return json.loads(payload)
        except json.JSONDecodeError:
            return None

    def put(self, dim: str, code: str, payload: dict) -> None:
        if dim not in TTL:
            return
        with self._conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO cache (key, dim, code, payload, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (f"{dim}|{code}", dim, code, json.dumps(payload, ensure_ascii=False), time.time()),
            )

    def purge_expired(self) -> int:
        """清理所有过期条目，返回删除行数。"""
        now = time.time()
        removed = 0
        with self._conn() as conn:
            for dim, ttl in TTL.items():
                cur = conn.execute(
                    "DELETE FROM cache WHERE dim = ? AND created_at < ?", (dim, now - ttl)
                )
                removed += cur.rowcount
        return removed

    def clear(self) -> int:
        with self._conn() as conn:
            cur = conn.execute("DELETE FROM cache")
            return cur.rowcount
