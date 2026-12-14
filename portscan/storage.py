"""本地存储：历史诊断记录与持仓模板（V1.1，PRD §7.2）。

与缓存共用 data/portscan.db，但分表存放；历史记录含持仓成本与数量，
界面须提供"一键清空"，并明确告知落盘位置。
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from .cache import DEFAULT_DIR
from .models import Holding


def _repair_mojibake(text: str) -> str:
    """历史遗留修复：早期版本把 SSE 按 ISO-8859-1 解码，综述中的中文被存成乱码，读取时还原一次。"""
    if not isinstance(text, str) or not text:
        return text
    try:
        return text.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return text


class Store:
    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else DEFAULT_DIR / "portscan.db"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init()

    def _conn(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=10)

    def _init(self) -> None:
        with self._conn() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS history ("
                " id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,"
                " mode TEXT NOT NULL, status TEXT NOT NULL, stock_count INTEGER NOT NULL,"
                " total_market_value REAL, total_pnl REAL, top3_concentration REAL,"
                " payload TEXT NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS templates ("
                " name TEXT PRIMARY KEY, created_at TEXT NOT NULL,"
                " stock_count INTEGER NOT NULL, payload TEXT NOT NULL)"
            )

    # ---------- 历史 ----------
    def save_history(self, mode: str, status: str, summary, results, report_text: str) -> int:
        payload = {
            "mode": mode,
            "status": status,
            "report_text": report_text,
            "summary": asdict(summary),
            "results": [asdict(r) for r in results],
        }
        with self._conn() as conn:
            cur = conn.execute(
                "INSERT INTO history (created_at, mode, status, stock_count,"
                " total_market_value, total_pnl, top3_concentration, payload)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    mode,
                    status,
                    len(results),
                    summary.total_market_value,
                    summary.total_pnl,
                    summary.top3_concentration,
                    json.dumps(payload, ensure_ascii=False),
                ),
            )
            return int(cur.lastrowid)

    def list_history(self, limit: int = 20) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT id, created_at, mode, status, stock_count, total_market_value,"
                " total_pnl, top3_concentration FROM history ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        keys = ("id", "created_at", "mode", "status", "stock_count",
                "total_market_value", "total_pnl", "top3_concentration")
        return [dict(zip(keys, r)) for r in rows]

    def get_history(self, record_id: int) -> dict | None:
        with self._conn() as conn:
            row = conn.execute("SELECT payload FROM history WHERE id = ?", (record_id,)).fetchone()
        if not row:
            return None
        payload = json.loads(row[0])
        payload["report_text"] = _repair_mojibake(payload.get("report_text", ""))
        return payload

    def clear_history(self) -> int:
        with self._conn() as conn:
            return conn.execute("DELETE FROM history").rowcount

    # ---------- 模板 ----------
    def save_template(self, name: str, holdings: list[Holding]) -> None:
        payload = json.dumps([asdict(h) for h in holdings], ensure_ascii=False)
        with self._conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO templates (name, created_at, stock_count, payload)"
                " VALUES (?, ?, ?, ?)",
                (name, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), len(holdings), payload),
            )

    def list_templates(self) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT name, created_at, stock_count FROM templates ORDER BY created_at DESC"
            ).fetchall()
        return [{"name": r[0], "created_at": r[1], "stock_count": r[2]} for r in rows]

    def get_template(self, name: str) -> list[dict] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT payload FROM templates WHERE name = ?", (name,)).fetchone()
        return json.loads(row[0]) if row else None

    def delete_template(self, name: str) -> int:
        with self._conn() as conn:
            return conn.execute("DELETE FROM templates WHERE name = ?", (name,)).rowcount

    def clear_all(self) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM history")
            conn.execute("DELETE FROM templates")
